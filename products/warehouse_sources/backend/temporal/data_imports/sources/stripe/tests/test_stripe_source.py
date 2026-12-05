import time
import shutil
import functools
import threading
import contextvars
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional, cast

import pytest
import time_machine
from unittest import mock
from unittest.mock import MagicMock, patch

from django.conf import settings

import orjson
import stripe as stripe_lib
import pyarrow as pa
import deltalake
from parameterized import parameterized
from stripe import ListObject
from structlog.types import FilteringBoundLogger

from posthog.integrations import IntegrationRecord
from posthog.models.integration import Integration, OauthIntegration

from products.warehouse_sources.backend.temporal.data_imports.external_data_job import (
    Any_Source_Errors,
    _non_retryable_error_message,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import table_from_py_list
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import error_message_matches
from products.warehouse_sources.backend.temporal.data_imports.sources.common.fanout_telemetry import (
    FANOUT_PARENT_ROWS_CONSUMED,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.warehouse_parent import (
    ParentTableRef,
    WarehouseParentSnapshotFileMissingError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.testing import (
    DriveResult,
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    always,
    scripted_network,
    source_inputs,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_event_columns import (
    EVENT_ID_COLUMN,
    EVENT_RANK_COLUMN,
    EVENT_TIME_COLUMN,
    WEBHOOK_EVENT_COLUMNS,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_events import latest_event_per_key
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_s3 import WebhookSourceManager
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.stripe import (
    StripeAuthMethodConfig,
    StripeBalanceHistoryAllCustomersConfig,
    StripeSourceConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe import stripe as stripe_module
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.constants import (
    ACCOUNT_RESOURCE_NAME,
    APPLICATION_FEE_RESOURCE_NAME,
    BALANCE_TRANSACTION_RESOURCE_NAME,
    BILLING_CREDIT_BALANCE_SUMMARY_RESOURCE_NAME,
    BILLING_CREDIT_BALANCE_TRANSACTION_RESOURCE_NAME,
    BILLING_CREDIT_GRANT_RESOURCE_NAME,
    BILLING_METER_RESOURCE_NAME,
    CHARGE_RESOURCE_NAME,
    CHECKOUT_SESSION_RESOURCE_NAME,
    CREDIT_NOTE_LINE_ITEM_RESOURCE_NAME,
    CREDIT_NOTE_RESOURCE_NAME,
    CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME,
    CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME,
    CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME,
    CUSTOMER_RESOURCE_NAME,
    DISCOUNT_RESOURCE_NAME,
    EARLY_FRAUD_WARNING_RESOURCE_NAME,
    ENTITLEMENTS_ACTIVE_ENTITLEMENT_RESOURCE_NAME,
    ENTITLEMENTS_FEATURE_RESOURCE_NAME,
    EVENT_RESOURCE_NAME,
    HISTORY_CAPTURED_AT_COLUMN,
    HISTORY_EVENT_ID_COLUMN,
    HISTORY_EVENT_TYPE_COLUMN,
    HISTORY_PREVIOUS_ATTRIBUTES_COLUMN,
    HISTORY_SNAPSHOT_EVENT_TYPE,
    INVOICE_ITEM_RESOURCE_NAME,
    INVOICE_LINE_ITEM_RESOURCE_NAME,
    INVOICE_PAYMENT_RESOURCE_NAME,
    INVOICE_RESOURCE_NAME,
    OUTBOUND_PAYMENT_RESOURCE_NAME,
    PAYMENT_INTENT_RESOURCE_NAME,
    PAYMENT_LINK_RESOURCE_NAME,
    PAYMENT_METHOD_HISTORY_MAPPING_KEY,
    PLAN_RESOURCE_NAME,
    PRICE_RESOURCE_NAME,
    PROMOTION_CODE_RESOURCE_NAME,
    QUOTE_RESOURCE_NAME,
    RESOURCE_TO_STRIPE_OBJECT_TYPE,
    RESOURCE_TO_STRIPE_WEBHOOK_EVENT,
    REVIEW_RESOURCE_NAME,
    SETUP_ATTEMPT_RESOURCE_NAME,
    SETUP_INTENT_RESOURCE_NAME,
    SHIPPING_RATE_RESOURCE_NAME,
    STRIPE_API_VERSION_ACACIA,
    STRIPE_API_VERSION_ENDIVE,
    SUBSCRIPTION_ITEM_RESOURCE_NAME,
    SUBSCRIPTION_RESOURCE_NAME,
    SUBSCRIPTION_SCHEDULE_RESOURCE_NAME,
    TAX_ID_RESOURCE_NAME,
    TAX_RATE_RESOURCE_NAME,
    TOPUP_RESOURCE_NAME,
    TRANSFER_RESOURCE_NAME,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.custom import (
    InvoiceListWithAllLines,
    RateLimitCallback,
    WebhookObjectRefetcher,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.settings import (
    ENDPOINTS,
    NON_PARTITIONED_ENDPOINTS,
    WEBHOOK_ONLY_ENDPOINTS,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source import (
    PERMISSIONS,
    STRIPE_OAUTH_MISSING_SCOPE_ERROR,
    STRIPE_OAUTH_REFRESH_FAILED_ERROR,
    StripeSource,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.stripe import (
    DEFAULT_LIMIT,
    SUBSCRIPTION_PAGE_LIMIT,
    V2_LIST_PAGE_LIMIT,
    StripeAuthenticationError,
    StripeNestedResource,
    StripePermissionError,
    StripeResource,
    StripeTransientError,
    StripeUnsupportedVersionError,
    StripeValidationError,
    _all_known_webhook_events,
    _coerce_incremental_cursor,
    _is_non_list_stripe_response,
    _is_truncated_stripe_list_response,
    _RateLimitRetryingRequestsClient,
    _scrub_client_secrets,
    _webhook_history_table_transformer,
    check_endpoint_permissions,
    create_webhook,
    get_rows,
    validate_credentials as validate_stripe_credentials,
)

_COMPLETE_LIST_BODY = b'{\n  "object": "list",\n  "data": [],\n  "has_more": false\n}'
# A list page cut off mid-string — what Stripe later fails to decode as "Invalid response body".
_TRUNCATED_LIST_BODY = (
    b'{\n  "object": "list",\n  "data": [\n    {\n      "id": "in_1",\n      "description": "a value that got cut'
)
# Webhook write responses are single objects, not lists — must never trigger the read-only retry.
_TRUNCATED_WEBHOOK_BODY = b'{\n  "object": "webhook_endpoint",\n  "id": "we_1",\n  "url": "https://example.com/cut'
# A truncated single object whose head contains the tokens "object" and "list" without being a
# list response (here `"type": "list.updated"`) — must not be mistaken for a truncated list.
_TRUNCATED_NON_LIST_WITH_LIST_TOKEN = (
    b'{\n  "object": "event",\n  "type": "list.updated",\n  "data": {\n    "id": "evt_1'
)
# A complete 2xx body returned where a list read expected `{"object": "list", ...}` — the SDK
# builds a plain StripeObject and auto_paging_iter crashes on the missing `is_empty` property.
_COMPLETE_NON_LIST_BODY = b'{\n  "object": "customer",\n  "id": "cus_1"\n}'


def _list_object(items):
    obj = MagicMock()
    obj.auto_paging_iter.return_value = iter(items)
    return obj


class _FakeStripeList:
    def __init__(self, objects):
        self._objects = objects

    def auto_paging_iter(self):
        return iter(self._objects)


class TestStripeGetRowsIncrementalCursor:
    @pytest.mark.parametrize(
        "value,expected",
        [
            (1700000000, 1700000000),
            (1700000000.0, 1700000000),
            # The persisted watermark is read back from JSON config as a numeric string.
            ("1700000000", 1700000000),
            (None, None),
            ("not-a-timestamp", None),
            (True, None),
        ],
    )
    def test_coerce_incremental_cursor(self, value, expected):
        assert _coerce_incremental_cursor(value) == expected

    def test_get_rows_handles_string_incremental_watermark(self):
        # Stripe object timestamps are ints, but the stored watermark can come back as a numeric
        # string. The cursor comparison must not crash with `'<=' not supported between instances
        # of 'int' and 'str'`, and must still stop once it reaches an object at/under the watermark.
        objects = [
            {"id": "ch_2", "created": 1700000100},
            {"id": "ch_1", "created": 1700000040},
        ]
        resource = StripeResource(method=lambda params: cast(ListObject[Any], _FakeStripeList(objects)))
        resumable_source_manager = mock.MagicMock()
        resumable_source_manager.can_resume.return_value = False

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.stripe._build_resources",
            return_value={"charge": resource},
        ):
            tables = list(
                get_rows(
                    api_key="sk_test_123",
                    endpoint="charge",
                    account_id=None,
                    db_incremental_field_last_value="1700000050",
                    db_incremental_field_earliest_value=None,
                    logger=mock.MagicMock(),
                    resumable_source_manager=resumable_source_manager,
                    api_version=STRIPE_API_VERSION_ACACIA,
                    should_use_incremental_field=True,
                )
            )

        rows = [row for table in tables for row in table.to_pylist()]
        assert [row["id"] for row in rows] == ["ch_2"]

    def test_backfill_branch_yields_all_earlier_objects_in_bounded_chunks(self):
        # The created[lt] backfill must yield every earlier object AND batch them into bounded chunks:
        # each yielded chunk is what makes the pipeline persist the `earliest` watermark, so a large
        # backfill checkpoints progress mid-attempt instead of restarting the whole scan on a
        # heartbeat timeout. A single giant batch (the previous behaviour) never checkpoints.
        objects = [{"id": f"ch_{i}", "created": 1700000000 - i} for i in range(5)]
        resource = StripeResource(method=lambda params: cast(ListObject[Any], _FakeStripeList(objects)))
        resumable_source_manager = mock.MagicMock()
        resumable_source_manager.can_resume.return_value = False

        with (
            mock.patch.object(stripe_module, "STRIPE_CHUNK_SIZE", 2),
            mock.patch.object(stripe_module, "_build_resources", return_value={"charge": resource}),
        ):
            tables = list(
                get_rows(
                    api_key="sk_test_123",
                    endpoint="charge",
                    account_id=None,
                    db_incremental_field_last_value=None,
                    db_incremental_field_earliest_value=1700000100,
                    logger=mock.MagicMock(),
                    resumable_source_manager=resumable_source_manager,
                    api_version=STRIPE_API_VERSION_ACACIA,
                    should_use_incremental_field=True,
                )
            )

        rows = [row for table in tables for row in table.to_pylist()]
        assert [row["id"] for row in rows] == [f"ch_{i}" for i in range(5)]
        assert len(tables) > 1


NOW = 1_800_000_000


def _stripe_list_api(objects: list[dict[str, Any]], field: str) -> Callable[[RecordedRequest], ScriptedResponse]:
    # Stripe filters on `created` even for an object that only shows another timestamp, such as an invoice item's `date`.
    def respond(request: RecordedRequest) -> ScriptedResponse:
        newer_than, up_to = request.param("created[gt]"), request.param("created[lte]")
        rows = [
            obj
            for obj in sorted(objects, key=lambda obj: (-obj[field], obj["id"]))
            if (newer_than is None or obj[field] > int(newer_than)) and (up_to is None or obj[field] <= int(up_to))
        ]
        ids = [obj["id"] for obj in rows]
        limit = int(request.param("limit") or DEFAULT_LIMIT)
        starting_after, ending_before = request.param("starting_after"), request.param("ending_before")
        if ending_before is not None:
            newer = rows[: ids.index(ending_before)]
            page, has_more = newer[-limit:], len(newer) > limit
        else:
            older = rows[ids.index(starting_after) + 1 :] if starting_after is not None else rows
            page, has_more = older[:limit], len(older) > limit
        return ScriptedResponse(json={"object": "list", "url": "/v1/list", "data": page, "has_more": has_more})

    return respond


def _v2_list_api(pages: dict[str | None, dict[str, Any]]) -> Callable[[RecordedRequest], ScriptedResponse]:
    def respond(request: RecordedRequest) -> ScriptedResponse:
        return ScriptedResponse(json=pages[request.param("page")])

    return respond


class TestStripeApiVersionDispatch:
    def _driver(self) -> SourceDriver:
        return SourceDriver(
            StripeSource(),
            StripeSourceConfig(auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test")),
        )

    @parameterized.expand(
        [
            ("acacia_pin", STRIPE_API_VERSION_ACACIA, STRIPE_API_VERSION_ACACIA),
            ("endive_pin", STRIPE_API_VERSION_ENDIVE, STRIPE_API_VERSION_ENDIVE),
            ("unpinned_takes_default", None, STRIPE_API_VERSION_ENDIVE),
        ]
    )
    def test_v1_list_sends_the_resolved_version(self, _name, pin, expected_header):
        result = self._driver().run(
            CHARGE_RESOURCE_NAME, _stripe_list_api([{"id": "ch_1", "created": NOW}], "created"), api_version=pin
        )

        assert result.raised is None
        assert result.paths == ["/v1/charges"]
        assert {request.headers["stripe-version"] for request in result.requests} == {expected_header}

    def test_v2_list_follows_next_page_url_under_endive(self):
        path = "/v2/money_management/outbound_payments"
        pages: dict[str | None, dict[str, Any]] = {
            None: {
                "data": [{"id": "obp_2", "created": "2026-10-29T10:00:00.000Z"}],
                "next_page_url": f"{path}?page=tok_2",
                "previous_page_url": None,
            },
            "tok_2": {
                "data": [{"id": "obp_1", "created": "2026-10-28T10:00:00.000Z"}],
                "next_page_url": None,
                "previous_page_url": f"{path}?page=tok_1",
            },
        }

        with mock.patch.object(stripe_module, "STRIPE_CHUNK_SIZE", 1):
            result = self._driver().run(
                OUTBOUND_PAYMENT_RESOURCE_NAME, _v2_list_api(pages), api_version=STRIPE_API_VERSION_ENDIVE
            )

        assert result.raised is None
        assert [row["id"] for table in result.rows for row in table.to_pylist()] == ["obp_2", "obp_1"]
        assert result.paths == [path, path]
        assert {request.headers["stripe-version"] for request in result.requests} == {STRIPE_API_VERSION_ENDIVE}
        # The v2 Money Management list endpoints reject DEFAULT_LIMIT (100) with "Limit must be
        # between 1 and 50" — the first request must ask for the v2-specific page size instead.
        assert result.requests[0].param("limit") == str(V2_LIST_PAGE_LIMIT)
        # A saved cursor would mark the next attempt as resumed, and a resumed full refresh appends.
        assert result.saved_states == []

    def test_v2_page_without_data_fails_instead_of_ending_the_list(self):
        pages: dict[str | None, dict[str, Any]] = {
            None: {"data": [{"id": "obp_2"}], "next_page_url": "/v2/money_management/outbound_payments?page=tok_2"},
            "tok_2": {},
        }

        result = self._driver().run(
            OUTBOUND_PAYMENT_RESOURCE_NAME, _v2_list_api(pages), api_version=STRIPE_API_VERSION_ENDIVE
        )

        assert isinstance(result.raised, stripe_lib.APIError)

    def test_v2_table_under_acacia_pin_fails_without_a_request(self):
        result = self._driver().run(
            OUTBOUND_PAYMENT_RESOURCE_NAME, _v2_list_api({}), api_version=STRIPE_API_VERSION_ACACIA
        )

        assert isinstance(result.raised, StripeUnsupportedVersionError)
        assert result.requests == []

    def test_v2_list_scopes_a_connected_account_with_stripe_context_not_stripe_account(self):
        # v1 lists (test_v1_list_sends_the_resolved_version) scope a connected account with
        # Stripe-Account; v2's money-management lists reject that header and need Stripe-Context
        # instead (see _stripe_v2_client). A request carrying the wrong one 401s every time.
        driver = SourceDriver(
            StripeSource(),
            StripeSourceConfig(
                auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test"),
                stripe_account_id="acct_connected",
            ),
        )
        pages: dict[str | None, dict[str, Any]] = {
            None: {"data": [{"id": "obp_1"}], "next_page_url": None, "previous_page_url": None}
        }

        result = driver.run(OUTBOUND_PAYMENT_RESOURCE_NAME, _v2_list_api(pages), api_version=STRIPE_API_VERSION_ENDIVE)

        assert result.raised is None
        assert {request.headers.get("stripe-context") for request in result.requests} == {"acct_connected"}
        assert all("stripe-account" not in request.headers for request in result.requests)

    def test_v2_generic_401_is_recognised_as_non_retryable(self):
        # The error-tracking issue this source's "does not have valid authentication credentials"
        # entry guards against: Stripe's generic 401 body, carrying none of the "Invalid"/"Expired
        # API Key provided" detail, raised on the v2 money-management list path.
        unauthorized = ScriptedResponse(
            status=401,
            json={
                "error": {
                    "type": "invalid_request_error",
                    "message": "The request does not have valid authentication credentials.",
                }
            },
        )

        result = self._driver().run(
            OUTBOUND_PAYMENT_RESOURCE_NAME, [unauthorized], api_version=STRIPE_API_VERSION_ENDIVE
        )

        assert isinstance(result.raised, stripe_lib.AuthenticationError)
        assert error_message_matches(str(result.raised), StripeSource().get_non_retryable_errors())

    @parameterized.expand(
        [
            ("acacia", STRIPE_API_VERSION_ACACIA, False),
            ("endive", STRIPE_API_VERSION_ENDIVE, True),
            ("unpinned", None, True),
        ]
    )
    def test_discovery_lists_v2_tables_only_where_the_pin_serves_them(self, _name, pin, listed):
        config = StripeSourceConfig(auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk"))
        names = {schema.name for schema in StripeSource().get_schemas(config, team_id=1, api_version=pin)}

        assert (OUTBOUND_PAYMENT_RESOURCE_NAME in names) is listed
        assert CHARGE_RESOURCE_NAME in names


class TestStripeLatestObjectsOldestFirst:
    @pytest.fixture(autouse=True)
    def _clock_past_every_object(self):
        with time_machine.travel(NOW + 3600, tick=False):
            yield

    def _sync(self, resource: str, objects: list[dict[str, Any]], field: str, watermark: int | None) -> DriveResult:
        result = SourceDriver(
            StripeSource(),
            StripeSourceConfig(auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test")),
        ).run(
            resource,
            _stripe_list_api(objects, field),
            incremental_field=field,
            db_incremental_field_last_value=watermark,
            api_version=STRIPE_API_VERSION_ACACIA,
        )
        assert result.raised is None
        return result

    @pytest.mark.parametrize(
        "resource, object_type, field, run_seconds, several_runs",
        [
            (CHARGE_RESOURCE_NAME, "charge", "created", 15 * 60, False),
            (CHARGE_RESOURCE_NAME, "charge", "created", 0, True),
            (INVOICE_ITEM_RESOURCE_NAME, "invoiceitem", "date", 0, True),
            (INVOICE_RESOURCE_NAME, "invoice", "created", 0, True),
        ],
        ids=["within_budget", "budget_spent", "invoice_item_by_date", "invoice_with_lines"],
    )
    def test_a_backlog_loads_each_object_once_across_runs(
        self, resource: str, object_type: str, field: str, run_seconds: int, several_runs: bool
    ) -> None:
        watermark = NOW - 40 * 86_400
        # Older objects are loaded already. Pairs share a timestamp, so a run must not stop between them.
        timestamps = [watermark - 86_400, watermark] + [NOW - 600 * (i // 2) for i in range(250)]
        objects: list[dict[str, Any]] = [
            {
                "id": f"obj_{i:03}",
                "object": object_type,
                field: timestamp,
                "lines": {"object": "list", "data": [], "has_more": False, "url": "/v1/lines"},
            }
            for i, timestamp in enumerate(timestamps)
        ]
        loaded: list[str] = []
        stopped_early: list[bool] = []
        with (
            patch.object(stripe_module, "INCREMENTAL_RUN_SECONDS", run_seconds),
            patch.object(WebhookSourceManager, "record_catch_up_incomplete", autospec=True) as record_incomplete,
        ):
            while rows := [
                row for table in self._sync(resource, objects, field, watermark).items for row in table.to_pylist()
            ]:
                stopped_early.append(record_incomplete.call_count > 0)
                record_incomplete.reset_mock()
                loaded.extend(row["id"] for row in rows)
                # The pipeline stages the newest value a desc source read as the run's watermark.
                watermark = max(row[field] for row in rows)

        assert sorted(loaded) == sorted(obj["id"] for obj in objects[2:])
        assert (len(stopped_early) > 1) is several_runs
        # A catch-up poll that stops at its budget must say so, or the webhook takes over with rows still unread.
        assert stopped_early == [True] * (len(stopped_early) - 1) + [False]

    @pytest.mark.parametrize("watermark", [None, NOW - 86_400], ids=["first_sync", "from_watermark"])
    def test_an_object_listed_late_in_its_second_loads_once(self, watermark: int | None) -> None:
        earlier = {"id": "ch_0", "object": "charge", "created": NOW - 3600}
        listed = {"id": "ch_1", "object": "charge", "created": NOW}
        late = {"id": "ch_2", "object": "charge", "created": NOW}
        loaded: list[str] = []
        for clock, charges in ((NOW + 5, [earlier, listed]), (NOW + 300, [earlier, listed, late])):
            with time_machine.travel(clock, tick=False):
                result = self._sync(CHARGE_RESOURCE_NAME, charges, "created", watermark)
            rows = [row for table in result.items for row in table.to_pylist()]
            loaded.extend(row["id"] for row in rows)
            watermark = max((row["created"] for row in rows), default=watermark)

        assert sorted(loaded) == ["ch_0", "ch_1", "ch_2"]

    def test_a_watermark_newer_than_the_bound_sends_no_request(self) -> None:
        charge = {"id": "ch_1", "object": "charge", "created": NOW + 1}
        with time_machine.travel(NOW + 5, tick=False):
            result = self._sync(CHARGE_RESOURCE_NAME, [charge], "created", NOW)

        assert result.requests == []
        assert result.items == []

    def test_an_initial_webhook_sync_loads_an_object_created_seconds_ago(self) -> None:
        async def schema_is_webhook(_manager: WebhookSourceManager) -> bool:
            return True

        charge = {"id": "ch_1", "object": "charge", "created": NOW}
        with (
            patch.object(WebhookSourceManager, "schema_is_webhook", schema_is_webhook),
            time_machine.travel(NOW + 5, tick=False),
        ):
            result = self._sync(CHARGE_RESOURCE_NAME, [charge], "created", None)

        assert [row["id"] for table in result.items for row in table.to_pylist()] == ["ch_1"]

    def test_a_backlog_with_nothing_at_or_before_the_watermark_loads_in_one_run(self) -> None:
        charges: list[dict[str, Any]] = [
            {"id": f"ch_{i:03}", "object": "charge", "created": NOW - 60 * i} for i in range(150)
        ]

        with patch.object(stripe_module, "INCREMENTAL_RUN_SECONDS", 0):
            result = self._sync(CHARGE_RESOURCE_NAME, charges, "created", NOW - 86_400)

        assert sorted(row["id"] for table in result.items for row in table.to_pylist()) == sorted(
            charge["id"] for charge in charges
        )

    def test_a_read_within_one_page_keeps_one_request(self) -> None:
        charges = [{"id": f"ch_{day}", "object": "charge", "created": NOW - day * 86_400} for day in (1, 300)]

        result = self._sync(CHARGE_RESOURCE_NAME, charges, "created", NOW - 3 * 365 * 86_400)

        assert len(result.requests) == 1
        assert [row["id"] for table in result.items for row in table.to_pylist()] == ["ch_1", "ch_300"]


class TestStripeFlatResourceResumeCursor:
    def test_restarts_listing_when_resume_cursor_no_longer_exists(self):
        # A cursor saved by a previous run can outlive the object it names (e.g. the
        # invoice_payment it pointed at was voided between runs). Without recovery, every retry
        # reloads the same stale cursor and 404s identically forever — this locks in restarting
        # the listing instead of getting the job permanently stuck.
        calls: list[dict] = []

        def method(params=None):
            calls.append(params or {})
            if (params or {}).get("starting_after") == "inpay_gone":
                raise stripe_lib.InvalidRequestError(
                    "No such invoice_payment: 'inpay_gone'",
                    "starting_after",
                    code="resource_missing",
                    http_status=404,
                )
            return cast(ListObject[Any], _FakeStripeList([{"id": "inpay_1"}, {"id": "inpay_2"}]))

        resource = StripeResource(method=method)
        resumable_source_manager = MagicMock()
        resumable_source_manager.can_resume.return_value = True
        resumable_source_manager.load_state.return_value = stripe_module.StripeResumeConfig(starting_after="inpay_gone")

        with (
            patch.object(stripe_module, "StripeClient"),
            patch.object(stripe_module, "_build_resources", return_value={INVOICE_PAYMENT_RESOURCE_NAME: resource}),
        ):
            tables = list(
                get_rows(
                    api_key="sk_test_123",
                    endpoint=INVOICE_PAYMENT_RESOURCE_NAME,
                    account_id=None,
                    db_incremental_field_last_value=None,
                    db_incremental_field_earliest_value=None,
                    logger=MagicMock(),
                    resumable_source_manager=resumable_source_manager,
                    api_version=STRIPE_API_VERSION_ACACIA,
                )
            )

        rows = [row for table in tables for row in table.to_pylist()]
        assert [row["id"] for row in rows] == ["inpay_1", "inpay_2"]
        # First call carries the stale cursor and 404s; the recovery call drops it entirely.
        assert calls == [{"limit": DEFAULT_LIMIT, "starting_after": "inpay_gone"}, {"limit": DEFAULT_LIMIT}]

    def test_continues_from_last_second_when_auto_paging_cursor_goes_stale_mid_run(self):
        # The SDK's own `auto_paging_iter()` resumes pagination with `starting_after=<last
        # listed item's id>`, not through our saved resume_params. When that item is deleted
        # between the page that listed it and the next-page request, the 404 happens on a
        # fresh run with no resume_params at all, so the resume_params-gated restart above
        # never covers it. Restarting would reach the same refused id, so the listing
        # continues from the last listed second instead and skips what it already listed.
        calls: list[dict] = []
        stale_error = stripe_lib.InvalidRequestError(
            "No such invoice_payment: 'inpay_1'", "starting_after", code="resource_missing", http_status=404
        )

        class _StalePageList:
            def auto_paging_iter(self):
                yield {"id": "inpay_1", "created": NOW}
                raise stale_error

        def method(params=None):
            calls.append(params or {})
            if len(calls) == 1:
                return cast(ListObject[Any], _StalePageList())
            return cast(
                ListObject[Any], _FakeStripeList([{"id": "inpay_1", "created": NOW}, {"id": "inpay_2", "created": NOW}])
            )

        resource = StripeResource(method=method)
        resumable_source_manager = MagicMock()
        resumable_source_manager.can_resume.return_value = False

        with (
            patch.object(stripe_module, "StripeClient"),
            patch.object(stripe_module, "_build_resources", return_value={INVOICE_PAYMENT_RESOURCE_NAME: resource}),
        ):
            tables = list(
                get_rows(
                    api_key="sk_test_123",
                    endpoint=INVOICE_PAYMENT_RESOURCE_NAME,
                    account_id=None,
                    db_incremental_field_last_value=None,
                    db_incremental_field_earliest_value=None,
                    logger=MagicMock(),
                    resumable_source_manager=resumable_source_manager,
                    api_version=STRIPE_API_VERSION_ACACIA,
                )
            )

        rows = [row for table in tables for row in table.to_pylist()]
        # inpay_1 was already listed at the boundary second, so the continuation skips it rather
        # than loading it twice.
        assert [row["id"] for row in rows] == ["inpay_1", "inpay_2"]
        # Neither call carries a cursor: the stale 404 came from the SDK's own pagination, and
        # there was no saved resume state to have passed one in the first place.
        assert calls == [{"limit": DEFAULT_LIMIT}, {"limit": DEFAULT_LIMIT, "created[lte]": NOW}]

    def test_other_invalid_request_errors_still_raise(self):
        def method(params=None):
            raise stripe_lib.InvalidRequestError("Invalid string", "expand", code="parameter_unknown", http_status=400)

        resource = StripeResource(method=method)
        resumable_source_manager = MagicMock()
        resumable_source_manager.can_resume.return_value = True
        resumable_source_manager.load_state.return_value = stripe_module.StripeResumeConfig(starting_after="inpay_1")

        with (
            patch.object(stripe_module, "StripeClient"),
            patch.object(stripe_module, "_build_resources", return_value={INVOICE_PAYMENT_RESOURCE_NAME: resource}),
        ):
            with pytest.raises(stripe_lib.InvalidRequestError):
                list(
                    get_rows(
                        api_key="sk_test_123",
                        endpoint=INVOICE_PAYMENT_RESOURCE_NAME,
                        account_id=None,
                        db_incremental_field_last_value=None,
                        db_incremental_field_earliest_value=None,
                        logger=MagicMock(),
                        resumable_source_manager=resumable_source_manager,
                        api_version=STRIPE_API_VERSION_ACACIA,
                    )
                )


class TestStripeRefusedPagingCursor:
    @pytest.mark.parametrize(
        "seconds_shared_at_page_end, recovers",
        [(3, True), (DEFAULT_LIMIT, False)],
        ids=["continues_by_created", "no_progress_raises"],
    )
    def test_a_listed_object_refused_as_cursor(self, seconds_shared_at_page_end: int, recovers: bool) -> None:
        # Stripe can list an object and still 404 its id as `starting_after`. A restart from the
        # beginning reaches the same page boundary, so the listing must stop using that id as a cursor.
        # The last objects of the first page share one second with the first two of the next page.
        shared_from = DEFAULT_LIMIT - seconds_shared_at_page_end
        payments = [
            {
                "id": f"inpay_{i:03}",
                "object": "invoice_payment",
                "created": NOW - (shared_from if shared_from <= i < DEFAULT_LIMIT + 2 else i),
            }
            for i in range(DEFAULT_LIMIT + 50)
        ]
        refused = payments[DEFAULT_LIMIT - 1]["id"]
        list_api = _stripe_list_api(payments, "created")

        def respond(request: RecordedRequest) -> ScriptedResponse:
            if request.param("starting_after") == refused:
                return ScriptedResponse(
                    status=404,
                    json={
                        "error": {
                            "type": "invalid_request_error",
                            "code": "resource_missing",
                            "message": f"No such invoice_payment: '{refused}'",
                        }
                    },
                )
            return list_api(request)

        result = SourceDriver(
            StripeSource(),
            StripeSourceConfig(auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test")),
        ).run(INVOICE_PAYMENT_RESOURCE_NAME, respond, api_version=STRIPE_API_VERSION_ACACIA)

        if recovers:
            assert result.raised is None
            loaded = [row["id"] for table in result.items for row in table.to_pylist()]
            assert sorted(loaded) == sorted(payment["id"] for payment in payments)
        else:
            assert isinstance(result.raised, stripe_lib.InvalidRequestError)
            assert "No such invoice_payment" in str(result.raised)


class TestStripeSource:
    def setup_method(self):
        self.source = StripeSource()

    @pytest.mark.parametrize(
        "observed_error",
        [
            # 403 raised mid-sync — `str(StripeError)` is "Request <id>: <message>", with no class
            # name, so these are matched on the stable message text rather than "PermissionError".
            "Request req_Zb0EgUuheEd4gf: Permission denied. The provided key 'rk_live_***j4va7j' does not have the required permissions for this endpoint on account 'acct_123'. Enabling \"Prices Read\" ('plan_read') permissions on this key would allow this request to continue.",
            "Request req_abc123: Only Stripe Connect platforms can work with other accounts. If you specified a client_id parameter, make sure it's correct.",
            # 401/403 surfaced as a requests HTTPError keep matching the existing URL-based keys.
            "401 Client Error: Unauthorized for url: https://api.stripe.com/v1/customers",
            "403 Client Error: Forbidden for url: https://api.stripe.com/v1/prices",
            # IP allowlist rejection — matched on the stable phrase, ignoring the appended IP address.
            "The API key provided does not allow requests from your IP address.",
            "The API key provided does not allow requests from your IP address (1.2.3.4).",
            # account_invalid: key not authorized for the configured account, or revoked app access.
            # Raised mid-sync as stripe.PermissionError, matched on the stable phrase (key/account redacted).
            "The provided key 'sk_test_***qPsl' does not have access to account 'stripe_s***less' (or that account does not exist). Application access may have been revoked.",
            # A publishable key was used where a secret/restricted key is required — matched on the
            # stable message text, ignoring the request id prefix.
            "Request req_abc123: This API call cannot be made with a publishable API key. Please use a secret API key. You can find a list of your API keys at https://dashboard.stripe.com/account/apikeys.",
            # A 400-class InvalidRequestError with no usable Stripe-provided detail, raised when
            # listing a specific customer's nested resources — every retry replays the same request
            # against the same customer and fails identically.
            "Request req_abc123: error_details_unknown",
            # The key belongs to a connected account, so Stripe refuses to nest Connect access two
            # levels deep when an "Account id" is also configured — a customer misconfiguration.
            "Request req_abc123: You cannot access the connected accounts of your platform's connected accounts.",
            # An Organization API key was used — Stripe rejects every request that omits the
            # Stripe-Context header these keys require, matched on the stable boilerplate text.
            "Please include the Stripe-Context header with your target account when using an Organization API key.",
        ],
    )
    def test_non_retryable_errors_match_permission_failures(self, observed_error):
        non_retryable_errors = self.source.get_non_retryable_errors()
        assert any(key in observed_error for key in non_retryable_errors)

    @pytest.mark.parametrize(
        "observed_error,expected_fragment",
        [
            # The finalization activity matches against a message Temporal prefixes with the failing
            # exception class, so the generic "PermissionError" key matches this failure too. The
            # customer must still get the guidance, not Stripe's raw text, which echoes their key and
            # account id back at them.
            (
                "PermissionError: The provided key 'rk_live_***AAAA' does not have access to account "
                "'acct_example' (or that account does not exist). Application access may have been revoked.",
                "isn't authorized for the configured Stripe account",
            ),
            # Stripe's own text names no fix a customer can act on. The guidance has to say what will,
            # which is removing the 'Account id' or switching to a platform key, since the rejection is
            # about the key/account combination and surfaces on any endpoint the sync calls, not one table.
            (
                "Request req_abc123: You cannot access the connected accounts of your platform's connected accounts.",
                "Account id",
            ),
            # Stripe's own text doesn't say which key type the customer should use instead, so the
            # guidance has to name it. Every call with an Organization key fails identically, since
            # it never carries the Stripe-Context header these keys require.
            (
                "Please include the Stripe-Context header with your target account when using an Organization API key.",
                "secret or restricted API key",
            ),
            # Stripe's own text doesn't say that only the API v2 money management tables need a
            # restricted key. The class prefix also makes the "PermissionError" catch-all match.
            (
                "PermissionError: Request req_abc123: Full access secret keys aren't allowed for this API. "
                "Create a new key with limited access permissions instead.",
                "OutboundPayment",
            ),
            # An OAuth token whose app permissions don't cover the endpoint (seen on Event). Stripe's
            # text names an app scope the user can't grant on the token.
            (
                "PermissionError: Request req_abc123: This application does not have the required permissions for "
                "this endpoint on account 'acct_example'. Having the 'read_only' scope would allow this "
                "request to continue.",
                "syncing for it was turned off",
            ),
        ],
    )
    def test_rejection_shows_actionable_message(self, observed_error, expected_fragment):
        message = _non_retryable_error_message(
            {**Any_Source_Errors, **self.source.get_non_retryable_errors()}, observed_error
        )
        assert message is not None
        assert expected_fragment in message

    @staticmethod
    def _oauth_integration(
        *, refreshed_seconds_ago: int, refresh_terminal: bool = False, invalid_grant_count: int = 0
    ) -> Integration:
        config: dict[str, Any] = {
            "expires_in": 3600,
            "refreshed_at": int(time.time()) - refreshed_seconds_ago,
            "refresh_terminal": refresh_terminal,
        }
        if invalid_grant_count:
            config["refresh_invalid_grant_count"] = invalid_grant_count
        return Integration(
            kind="stripe",
            config=config,
            sensitive_config={"access_token": "old-token", "refresh_token": "refresh-token"},
        )

    def _get_oauth_api_key(self, integration: Integration, fake_refresh: Callable[..., IntegrationRecord]) -> str:
        config = StripeSourceConfig(auth_method=StripeAuthMethodConfig(selection="oauth", stripe_integration_id=1))
        with (
            mock.patch.object(self.source, "get_oauth_integration", return_value=integration),
            mock.patch.object(OauthIntegration, "refresh_access_token", fake_refresh),
        ):
            return self.source._get_api_key(config, team_id=1)

    def test_transient_refresh_failure_with_expired_token_raises_retryable_error(self) -> None:
        integration = self._oauth_integration(refreshed_seconds_ago=7200)

        with pytest.raises(ValueError) as exc_info:
            self._get_oauth_api_key(integration, lambda oauth: oauth.integration)

        assert str(exc_info.value) == STRIPE_OAUTH_REFRESH_FAILED_ERROR

    @pytest.mark.parametrize(
        "refreshed_seconds_ago,refresh_terminal,invalid_grant_count,refresh_outcome,expect_refresh,expected_token",
        [
            pytest.param(60, False, 0, "success", False, "old-token", id="fresh_token"),
            pytest.param(7200, False, 0, "success", True, "new-token", id="expired_token_refreshed"),
            # Stripe can reject the refresh token while the stored access token still works, so
            # these keep the stored token and let Stripe's own 401 decide.
            pytest.param(60, True, 0, "success", False, "old-token", id="terminal_with_fresh_token"),
            pytest.param(7200, True, 0, "success", False, "old-token", id="terminal_with_expired_token"),
            pytest.param(7200, False, 0, "invalid_grant", True, "old-token", id="grant_rejected_by_refresh"),
            pytest.param(7200, False, 4, "terminal", True, "old-token", id="terminal_after_failed_refresh"),
            pytest.param(7200, False, 2, "success", True, "new-token", id="grant_streak_refreshed"),
        ],
    )
    def test_oauth_integration_returns_usable_token(
        self,
        refreshed_seconds_ago: int,
        refresh_terminal: bool,
        invalid_grant_count: int,
        refresh_outcome: str,
        expect_refresh: bool,
        expected_token: str,
    ) -> None:
        integration = self._oauth_integration(
            refreshed_seconds_ago=refreshed_seconds_ago,
            refresh_terminal=refresh_terminal,
            invalid_grant_count=invalid_grant_count,
        )
        refreshes: list[bool] = []

        def fake_refresh(oauth: OauthIntegration) -> IntegrationRecord:
            refreshes.append(True)
            row_config = oauth.integration.config
            if refresh_outcome == "success":
                oauth.integration.sensitive_config["access_token"] = "new-token"
                row_config["refreshed_at"] = int(time.time())
                row_config.pop("refresh_invalid_grant_count", None)
            else:
                row_config["refresh_invalid_grant_count"] = invalid_grant_count + 1
                if refresh_outcome == "terminal":
                    row_config["refresh_terminal"] = True
            return oauth.integration

        assert self._get_oauth_api_key(integration, fake_refresh) == expected_token
        assert bool(refreshes) is expect_refresh

    @pytest.mark.parametrize(
        "webhook_on", [pytest.param(True, id="webhook_run"), pytest.param(False, id="polling_run")]
    )
    def test_terminal_oauth_integration_keeps_syncing_with_stored_token(self, webhook_on: bool) -> None:
        config = StripeSourceConfig(auth_method=StripeAuthMethodConfig(selection="oauth", stripe_integration_id=1))
        integration = self._oauth_integration(refreshed_seconds_ago=7200, refresh_terminal=True)
        customer = {"id": "cus_1", "object": "customer", "created": 1700000000}
        webhook_files = [[_event_row("evt_1", "customer.updated", 1700000100, customer)]] if webhook_on else None

        def stripe_api(request: RecordedRequest) -> ScriptedResponse:
            return ScriptedResponse(json={"object": "list", "url": request.path, "data": [customer], "has_more": False})

        with (
            mock.patch.object(self.source, "get_oauth_integration", return_value=integration),
            mock.patch.object(OauthIntegration, "refresh_access_token", side_effect=AssertionError("refreshed")),
        ):
            result = SourceDriver(self.source, config, webhook_files=webhook_files).run(
                CUSTOMER_RESOURCE_NAME, stripe_api
            )

        assert result.raised is None
        assert [row["id"] for row in pa.concat_tables(result.items).to_pylist()] == ["cus_1"]
        if webhook_on:
            assert result.requests == []
        else:
            assert result.requests
            assert {request.headers.get("authorization") for request in result.requests} == {"Bearer old-token"}

    @pytest.mark.parametrize(
        "refresh_terminal,expect_retryable",
        [
            pytest.param(False, True, id="refresh_can_still_recover"),
            pytest.param(True, False, id="terminal"),
        ],
    )
    def test_rejected_stored_token_stays_retryable_until_refresh_is_terminal(
        self, refresh_terminal: bool, expect_retryable: bool
    ) -> None:
        config = StripeSourceConfig(auth_method=StripeAuthMethodConfig(selection="oauth", stripe_integration_id=1))
        integration = self._oauth_integration(
            refreshed_seconds_ago=7200, refresh_terminal=refresh_terminal, invalid_grant_count=1
        )
        expired = ScriptedResponse(
            status=401,
            json={"error": {"type": "invalid_request_error", "message": "Expired API Key provided: sk_live_***abcd"}},
        )

        def rejected_refresh(oauth: OauthIntegration) -> IntegrationRecord:
            oauth.integration.config["refresh_invalid_grant_count"] = 2
            return oauth.integration

        with (
            mock.patch.object(self.source, "get_oauth_integration", return_value=integration),
            mock.patch.object(OauthIntegration, "refresh_access_token", rejected_refresh),
        ):
            result = SourceDriver(self.source, config).run(CUSTOMER_RESOURCE_NAME, always(expired))

        non_retryable = self.source.get_non_retryable_errors()
        assert result.raised is not None
        assert error_message_matches(str(result.raised), non_retryable) is not expect_retryable
        if expect_retryable:
            assert str(result.raised) == STRIPE_OAUTH_REFRESH_FAILED_ERROR

    @pytest.mark.parametrize(
        "other_error",
        [
            # Rate limits are transient (Retry-After-bounded) — must never disable the source.
            "Request req_abc123: Request rate limit exceeded. You can learn more about rate limits here https://stripe.com/docs/rate-limits.",
        ],
    )
    def test_non_retryable_errors_do_not_match_transient(self, other_error):
        non_retryable_errors = self.source.get_non_retryable_errors()
        assert not any(key in other_error for key in non_retryable_errors)

    @pytest.mark.parametrize(
        "observed_error",
        [
            # A RateLimitError that survives _RateLimitRetryingRequestsClient's in-process backoff
            # still gets retried by Temporal at the activity level; it must be classified as
            # retryable so it's logged as a warning rather than tracked as an exception.
            "Request req_abc123: Request rate limit exceeded. You can learn more about rate limits here "
            "https://stripe.com/docs/rate-limits.",
            # A generic backend APIError that survives the SDK's own in-process 5xx retries, one of at
            # least two known server-generated phrasings for the same "our fault, try again" condition.
            "Request req_abc123: Error while communicating with one of our backends.  Sorry about "
            "that!  We have been notified of the problem.  If you have any questions, we can help "
            "at https://support.stripe.com/.",
            "Request req_abc123: Sorry, something went wrong. We've already been notified of the "
            "problem, but if you need any help, you can reach us at https://support.stripe.com/contact.",
            # Stripe's generic message for a 5xx it can't attribute to a specific cause, arriving
            # without the "notified of the problem" boilerplate. The SDK's own retry loop already
            # exhausted `max_network_retries` before this reaches us, so it's the same self-recovering
            # shape as an exhausted rate limit.
            "Request req_hOaEpFmCP1VADa: An unknown error occurred",
        ],
    )
    def test_retryable_errors_match_transient_stripe_errors(self, observed_error):
        # Matched via the same case-insensitive helper the production path uses
        # (`_handle_import_error`), not a case-sensitive substring check.
        retryable_errors = self.source.get_retryable_errors()
        assert error_message_matches(observed_error, retryable_errors)

    @pytest.mark.parametrize(
        "config,expected_message",
        [
            # OAuth selected but the integration was never linked (or was deleted): `_get_api_key`
            # raises ValueError("Missing Stripe integration ID"), an internal string the user can't
            # act on. validate_credentials must translate it to the reconnect guidance.
            (
                StripeSourceConfig(auth_method=StripeAuthMethodConfig(selection="oauth", stripe_integration_id=None)),
                "Stripe integration ID is not configured. Please reconnect your Stripe account.",
            ),
            (
                StripeSourceConfig(auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key=None)),
                "Stripe API key is not configured. Please update the source configuration.",
            ),
        ],
    )
    def test_validate_credentials_missing_config_returns_friendly_message(self, config, expected_message):
        ok, message = self.source.validate_credentials(config, team_id=1)

        assert ok is False
        assert message == expected_message

    @pytest.mark.parametrize(
        "error,expected_reason",
        [
            pytest.param("Integration not found: 42", "no longer available", id="integration_deleted"),
            pytest.param(STRIPE_OAUTH_REFRESH_FAILED_ERROR, "couldn't be refreshed", id="refresh_failed"),
        ],
    )
    def test_delete_webhook_skips_gracefully_when_key_is_unavailable(self, error: str, expected_reason: str) -> None:
        # Webhook cleanup runs when a source is deleted, by which point the OAuth integration may
        # already be gone and `get_oauth_integration` raises "Integration not found". delete_webhook
        # must report the skip: raising leaves the caller's hog function enabled and captures noise
        # on an otherwise-successful deletion. The reported error must not echo the integration id,
        # which reaches the API response.
        config = StripeSourceConfig(auth_method=StripeAuthMethodConfig(selection="oauth", stripe_integration_id=42))

        with mock.patch.object(self.source, "get_oauth_integration", side_effect=ValueError(error)):
            result = self.source.delete_webhook(config, "https://example.com/webhook", team_id=1)

        assert result.success is False
        assert "42" not in (result.error or "")
        assert expected_reason in (result.error or "")

    def test_parse_config_reads_flat_oauth_auth_method(self):
        # The source API accepts a flat payload, so an OAuth connection arrives as
        # `auth_method: "oauth"` with the integration id as a sibling. Parsing must pick the
        # OAuth branch; the api_key default would report a missing API key for an account the
        # user connected with OAuth.
        config = self.source.parse_config({"auth_method": "oauth", "stripe_integration_id": 123})

        assert config.auth_method.selection == "oauth"
        assert config.auth_method.stripe_integration_id == 123

    def test_validate_credentials_does_not_echo_rejected_key(self):
        # Stripe's 401 body echoes the submitted key verbatim; here the user pasted a password into
        # the key field. The validation message must not leak it into the toast or analytics event.
        pasted_secret = "Ammgad1979@"
        config = StripeSourceConfig(
            auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key=pasted_secret)
        )

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.validate_stripe_credentials",
            side_effect=StripeAuthenticationError(f"Invalid API Key provided: {pasted_secret}"),
        ):
            ok, message = self.source.validate_credentials(config, team_id=1)

        assert ok is False
        assert message is not None
        assert pasted_secret not in message
        assert message.startswith("Stripe rejected the API key.")

    def test_validate_credentials_transient_error_returns_retry_message(self):
        # A Stripe-side 5xx during the probe is transient and unrelated to the key. The user must
        # get a retry hint, not Stripe's internal text reported as a permanent validation failure.
        config = StripeSourceConfig(
            auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="rk_live_x")
        )

        with mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.validate_stripe_credentials",
            side_effect=StripeTransientError("Error while communicating with one of our backends. Sorry about that!"),
        ):
            ok, message = self.source.validate_credentials(config, team_id=1)

        assert ok is False
        assert message is not None
        assert "try again" in message.lower()
        assert "one of our backends" not in message
        assert "validation failed" not in message.lower()

    @pytest.mark.parametrize(
        "selection,missing_permissions,expected_message",
        [
            (
                "api_key",
                {
                    "Event": "The provided key 'rk_live_***abc' does not have the required permissions for this "
                    "endpoint on account 'acct_123'. Having the 'rak_event_read' permission would allow this "
                    "request to continue."
                },
                "Stripe credentials lack permissions for Event. In Stripe, add these permissions to your "
                "restricted API key: rak_event_read.",
            ),
            (
                "api_key",
                {
                    "Quote": "Having the 'rak_quote_read' permission would allow this request to continue.",
                    "Event": "Having the 'rak_event_read' permission would allow this request to continue.",
                    "SubscriptionItem (Subscription)": "Having the 'rak_subscription_read' permission would allow "
                    "this request to continue.",
                },
                "Stripe credentials lack permissions for Quote, Event, SubscriptionItem (Subscription). In Stripe, "
                "add these permissions to your restricted API key: rak_event_read, rak_quote_read, "
                "rak_subscription_read.",
            ),
            (
                "api_key",
                {"Event": "This application does not have the required permissions for this endpoint."},
                "Stripe credentials lack permissions for Event.",
            ),
            (
                "oauth",
                {
                    "Event": "This application does not have the required permissions for this endpoint on account "
                    "'acct_123'. Having the 'read_only' scope would allow this request to continue."
                },
                "The PostHog Stripe app doesn't have access to Event. "
                "Connect Stripe with a restricted API key that has read access instead.",
            ),
            (
                "oauth",
                {
                    "Event": "The provided key 'sk_live_***abc' does not have access to account 'acct_123' (or that "
                    "account does not exist). Application access may have been revoked."
                },
                "Stripe rejected the request because your API key isn't authorized for the configured Stripe account. "
                "Remove or correct the 'Account id' in your source settings if your key belongs directly to the "
                "account. If you connected via OAuth, the application access may have been revoked — reconnect your "
                "Stripe account.",
            ),
            (
                "oauth",
                {"Event": "This application does not have the required permissions for this endpoint."},
                "Stripe credentials lack permissions for Event.",
            ),
            (
                "api_key",
                {
                    "OutboundPayment": "Request req_abc123: Full access secret keys aren't allowed for this API. "
                    "Create a new key with limited access permissions instead."
                },
                "Stripe credentials lack permissions for OutboundPayment.",
            ),
        ],
    )
    def test_validate_credentials_permission_error_names_stripe_scopes(
        self, selection, missing_permissions, expected_message
    ):
        config = StripeSourceConfig(
            auth_method=StripeAuthMethodConfig(
                selection=selection, stripe_secret_key="rk_live_x", stripe_integration_id=1
            )
        )

        with (
            mock.patch.object(self.source, "_get_api_key", return_value="rk_live_x"),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.validate_stripe_credentials",
                side_effect=StripePermissionError(missing_permissions),
            ),
        ):
            ok, message = self.source.validate_credentials(config, team_id=1)

        assert ok is False
        assert message == expected_message

    @pytest.mark.parametrize("selection,shows_oauth_guidance", [("oauth", True), ("api_key", False)])
    def test_endpoint_permissions_explain_oauth_missing_scope(self, selection, shows_oauth_guidance):
        config = StripeSourceConfig(
            auth_method=StripeAuthMethodConfig(
                selection=selection, stripe_secret_key="rk_live_x", stripe_integration_id=1
            )
        )

        def stripe(request: RecordedRequest) -> ScriptedResponse:
            if request.path == "/v1/events":
                return ScriptedResponse(
                    status=403,
                    json={
                        "error": {
                            "type": "invalid_request_error",
                            "message": "This application does not have the required permissions for this endpoint "
                            "on account 'acct_example'. Having the 'read_only' scope would allow this request "
                            "to continue.",
                        }
                    },
                )
            return ScriptedResponse(json={"object": "list", "data": [], "has_more": False, "url": request.path})

        with (
            mock.patch.object(self.source, "_get_api_key", return_value="rk_live_x"),
            scripted_network(stripe),
        ):
            result = self.source.get_endpoint_permissions(config, team_id=1, endpoints=["Customer", "Event"])

        assert result["Customer"] is None
        if shows_oauth_guidance:
            assert result["Event"] == STRIPE_OAUTH_MISSING_SCOPE_ERROR
        else:
            assert "Having the 'read_only' scope" in (result["Event"] or "")

    @pytest.mark.parametrize(
        "stripe_error,expected_start",
        [
            ("Invalid request (check your request parameters)", "Stripe couldn't read your account"),
            ("This API call cannot be made with a publishable API key.", "Your Stripe API key is a publishable key"),
        ],
    )
    def test_validate_credentials_validation_error_hides_raw_stripe_text(self, stripe_error, expected_start):
        config = StripeSourceConfig(
            auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="rk_live_x")
        )

        with (
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.validate_stripe_credentials",
                side_effect=StripeValidationError({"Customer": stripe_error}),
            ),
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.capture_exception"
            ),
        ):
            ok, message = self.source.validate_credentials(config, team_id=1)

        assert ok is False
        assert message is not None
        assert message.startswith(expected_start)
        assert stripe_error not in message

    @pytest.mark.parametrize(
        "body,expected",
        [
            (_TRUNCATED_LIST_BODY, True),
            (_TRUNCATED_LIST_BODY.decode(), True),  # str bodies behave the same as bytes
            (_COMPLETE_LIST_BODY, False),  # complete responses always close with "}"
            (_TRUNCATED_WEBHOOK_BODY, False),  # truncated, but a single object — not a list read
            # truncated non-list whose head still contains the "object" and "list" tokens
            (_TRUNCATED_NON_LIST_WITH_LIST_TOKEN, False),
            (b'{\n  "object": "webhook_endpoint",\n  "id": "we_1"\n}', False),
            (b"", False),
            (None, False),
        ],
    )
    def test_is_truncated_stripe_list_response(self, body, expected):
        assert _is_truncated_stripe_list_response(body) is expected

    @pytest.mark.parametrize(
        "response,num_retries,expected",
        [
            # 2xx with a truncated list body is retried while budget remains...
            ((_TRUNCATED_LIST_BODY, 200, {}), 0, True),
            # ...but not once the network-retry budget is exhausted.
            ((_TRUNCATED_LIST_BODY, 200, {}), 2, False),
            # A complete 2xx list body is not retried.
            ((_COMPLETE_LIST_BODY, 200, {}), 0, False),
            # A truncated single-object (webhook write) body is not retried.
            ((_TRUNCATED_WEBHOOK_BODY, 200, {}), 0, False),
            # A truncated non-list body that merely mentions "list" is not retried.
            ((_TRUNCATED_NON_LIST_WITH_LIST_TOKEN, 200, {}), 0, False),
            # 429s stay retryable (regression guard for the existing rate-limit handling).
            ((b'{\n  "error": {}\n}', 429, {}), 0, True),
            # A 429 outlives the network-retry budget on its own, larger one...
            ((b'{\n  "error": {}\n}', 429, {}), 2, True),
            ((b'{\n  "error": {}\n}', 429, {}), stripe_module.RATE_LIMIT_RETRIES, False),
            # ...unless Stripe says a retry is pointless.
            ((b'{\n  "error": {}\n}', 429, {"stripe-should-retry": "false"}), 0, False),
        ],
    )
    def test_rate_limit_client_should_retry(self, response, num_retries, expected):
        client = _RateLimitRetryingRequestsClient()
        assert client._should_retry(response, None, num_retries=num_retries, max_network_retries=2) is expected

    def test_rate_limit_client_reports_retry_after_to_the_throttle_callback(self):
        seen: list[Optional[float]] = []
        client = _RateLimitRetryingRequestsClient(on_rate_limited=seen.append)

        client._should_retry((b"{}", 429, {"retry-after": "7"}), None, num_retries=0, max_network_retries=2)
        client._should_retry((b"{}", 429, {}), None, num_retries=0, max_network_retries=2)
        client._should_retry((b"{}", 500, {}), None, num_retries=0, max_network_retries=2)

        assert seen == [7, None]

    @pytest.mark.parametrize(
        "body,expected",
        [
            (_COMPLETE_NON_LIST_BODY, True),
            (_COMPLETE_NON_LIST_BODY.decode(), True),  # str bodies behave the same as bytes
            (b"{}", True),  # a bare object with no marker is still not a list
            (_COMPLETE_LIST_BODY, False),  # a genuine list carries "object": "list"
            (_TRUNCATED_LIST_BODY, False),  # unclosed — handled by the truncation check instead
            (_TRUNCATED_WEBHOOK_BODY, False),  # unclosed single object, not a complete body
            (b"", False),
            (None, False),
        ],
    )
    def test_is_non_list_stripe_response(self, body, expected):
        assert _is_non_list_stripe_response(body) is expected

    @pytest.mark.parametrize(
        "method,num_retries,expected",
        [
            # A GET (list read) that returns a complete non-list body is retried while budget remains.
            ("get", 0, True),
            # ...but not once the network-retry budget is exhausted.
            ("get", 2, False),
            # A write's single-object response must never be retried on shape alone.
            ("post", 0, False),
        ],
    )
    def test_rate_limit_client_retries_non_list_read_only_for_gets(self, method, num_retries, expected):
        client = _RateLimitRetryingRequestsClient()
        client._last_request_method = method
        response: tuple[bytes, int, dict[str, str]] = (_COMPLETE_NON_LIST_BODY, 200, {})
        assert client._should_retry(response, None, num_retries=num_retries, max_network_retries=2) is expected

    def test_request_records_method_for_scoping(self):
        client = _RateLimitRetryingRequestsClient()
        with patch.object(stripe_lib.RequestsClient, "request", return_value=(b"{}", 200, {})):
            client.request("GET", "https://api.stripe.com/v1/customers", {})
        assert client._last_request_method == "get"


def _recording_nested_method(missing=()):
    """A nested list method that records the parents it was called for.

    A real function rather than a mock: the sweep routes the parent id by inspecting the
    method's signature, so a signature-less mock would receive it inside `params` instead and
    the test would not exercise the path production takes.
    """
    probed: list[str] = []

    def _nested(customer, params):
        probed.append(customer)
        if customer in missing:
            raise stripe_lib.InvalidRequestError("No such customer", param="customer", code="resource_missing")
        return _list_object([{"id": f"cbt_{customer}"}])

    return _nested, probed


def _write_customer_parent_table(tmp_path, customers) -> str:
    """The parent schema's synced Delta table, as the warehouse path would find it."""
    uri = str(tmp_path / "stripe_customer")
    deltalake.write_deltalake(
        uri,
        pa.table(
            {
                "id": [customer["id"] for customer in customers],
                "balance": [customer.get("balance") for customer in customers],
            }
        ),
    )
    return uri


def _run_nested_get_rows(
    nested_method,
    parent_objects=None,
    parent_has_nested=None,
    resumable_source_manager=None,
    warehouse_parent=None,
    parent_method=None,
    can_resume=False,
    logger: FilteringBoundLogger | None = None,
):
    if parent_objects is None:
        parent_objects = [{"id": "cus_ok1"}, {"id": "cus_gone"}, {"id": "cus_ok2"}]
    parent = StripeResource(method=parent_method or (lambda **kwargs: _list_object(parent_objects)))
    resource = StripeNestedResource(
        method=nested_method,
        nested_parent_param="customer",
        parent_id="id",
        parent=parent,
        parent_name=CUSTOMER_RESOURCE_NAME,
        parent_has_nested=parent_has_nested,
    )

    if resumable_source_manager is None:
        resumable_source_manager = MagicMock()
    resumable_source_manager.can_resume.return_value = can_resume

    with (
        patch.object(stripe_module, "StripeClient"),
        patch.object(
            stripe_module,
            "_build_resources",
            return_value={CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME: resource},
        ),
    ):
        rows: list[dict] = []
        for table in get_rows(
            api_key="sk_test_123",
            endpoint=CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME,
            account_id=None,
            db_incremental_field_last_value=None,
            db_incremental_field_earliest_value=None,
            logger=logger or MagicMock(),
            resumable_source_manager=resumable_source_manager,
            api_version=STRIPE_API_VERSION_ACACIA,
            warehouse_parent=warehouse_parent,
        ):
            rows.extend(table.to_pylist())
    return rows


class TestValidateCredentialsTransientClassification:
    @pytest.mark.parametrize(
        "error",
        [
            stripe_lib.APIError("Error while communicating with one of our backends. Sorry about that!"),
            stripe_lib.APIConnectionError("Unexpected error communicating with Stripe."),
            stripe_lib.RateLimitError("Too many requests."),
        ],
    )
    def test_probe_backend_failure_raises_transient_not_validation(self, error):
        # These are Stripe-unavailable failures, not credential problems: the probe must raise
        # StripeTransientError so the caller offers a retry rather than a validation failure.
        def boom(params=None):
            raise error

        resource = StripeResource(method=boom)
        with patch.object(stripe_module, "_build_resources", return_value={CUSTOMER_RESOURCE_NAME: resource}):
            with pytest.raises(StripeTransientError):
                validate_stripe_credentials("rk_live_x", endpoints=None)

    def test_check_endpoint_permissions_records_transient_without_raising(self):
        # The schema-selection permissions map must stay whole during a Stripe outage: a transient
        # error is recorded as the endpoint's reason, not raised out of check_endpoint_permissions.
        def boom(params=None):
            raise stripe_lib.APIError("Error while communicating with one of our backends. Sorry about that!")

        resource = StripeResource(method=boom)
        with patch.object(stripe_module, "_build_resources", return_value={CUSTOMER_RESOURCE_NAME: resource}):
            results = check_endpoint_permissions("rk_live_x", [CUSTOMER_RESOURCE_NAME])

        assert results[CUSTOMER_RESOURCE_NAME] is not None


class TestStripeNestedResourceGetRows:
    def test_skips_parent_deleted_mid_sync(self):
        def nested_method(customer=None, params=None):
            if customer == "cus_gone":
                raise stripe_lib.InvalidRequestError(
                    f"No such customer: '{customer}'", "customer", code="resource_missing", http_status=404
                )
            return _list_object([{"id": f"cbt_{customer}", "amount": 100}])

        rows = _run_nested_get_rows(nested_method)

        assert {row["customer"] for row in rows} == {"cus_ok1", "cus_ok2"}

    def test_other_invalid_request_errors_still_raise(self):
        def nested_method(customer=None, params=None):
            raise stripe_lib.InvalidRequestError("Invalid string", "expand", code="parameter_unknown", http_status=400)

        with pytest.raises(stripe_lib.InvalidRequestError):
            _run_nested_get_rows(nested_method)

    def test_parent_has_nested_skips_filtered_parents_without_calling(self):
        called_for: list[str] = []

        def nested_method(customer=None, params=None):
            called_for.append(customer)
            return _list_object([{"id": f"cbt_{customer}", "amount": 100}])

        # Only customers with a non-zero balance should trigger the nested call.
        rows = _run_nested_get_rows(
            nested_method,
            parent_objects=[
                {"id": "cus_zero", "balance": 0},
                {"id": "cus_credit", "balance": -500},
                {"id": "cus_owed", "balance": 1500},
            ],
            parent_has_nested=stripe_module._customer_might_have_balance_transactions,
        )

        # cus_zero is skipped entirely — no API call, no rows.
        assert called_for == ["cus_credit", "cus_owed"]
        assert {row["customer"] for row in rows} == {"cus_credit", "cus_owed"}

    @pytest.mark.parametrize(
        "checkpoint_parents,checkpoint_seconds,expected_positions,expected_rows_totals",
        [
            (3, 3600.0, ["cus_2", "cus_5"], [3, 6, 8]),
            (1000, 0.0, [f"cus_{i}" for i in range(7)], [1, 2, 3, 4, 5, 6, 7, 8]),
        ],
        ids=["by_parent_count", "by_elapsed_time"],
    )
    def test_sparse_sweep_checkpoints_and_reaches_a_safe_point(
        self, checkpoint_parents, checkpoint_seconds, expected_positions, expected_rows_totals
    ):
        # A nested resource where no parent has data (CustomerPaymentMethod over customers with no
        # stored payment method) never fills a chunk, so the row-driven checkpoint never fires and
        # a killed run restarted the whole customer walk. Position must be recorded by parents
        # walked or time spent, regardless of how few rows come back, and each such checkpoint is
        # where the sweep can hand off during a worker shutdown.
        def nested_method(customer=None, params=None):
            return _list_object([])

        manager = MagicMock()
        logger = MagicMock()
        with (
            patch.object(stripe_module, "NESTED_SWEEP_CHECKPOINT_PARENTS", checkpoint_parents),
            patch.object(stripe_module, "NESTED_SWEEP_CHECKPOINT_SECONDS", checkpoint_seconds),
        ):
            rows = _run_nested_get_rows(
                nested_method,
                parent_objects=[{"id": f"cus_{i}"} for i in range(8)],
                resumable_source_manager=manager,
                logger=logger,
            )

        assert rows == []
        assert [call.args[0].starting_after for call in manager.save_state.call_args_list] == expected_positions
        manager.committing.assert_not_called()
        assert manager.safe_point.call_count == len(expected_positions)
        # The pipeline kills this loop mid-sweep on a worker shutdown, so every checkpoint carries
        # the running fan-out size instead of leaving the attempt's only line until after the loop.
        assert [call.kwargs["rows_total"] for call in logger.info.call_args_list] == expected_rows_totals

    def test_query_param_service_receives_parent_in_params(self):
        # Flat Stripe services with a required filter (e.g. entitlements.active_entitlements.list)
        # expose the parent only inside `params`, not as a method keyword — passing it as a kwarg
        # raised TypeError: unexpected keyword argument.
        seen_customers: list[str] = []

        def nested_method(params=None):
            seen_customers.append(params["customer"])
            return _list_object([{"id": f"ent_{params['customer']}"}])

        rows = _run_nested_get_rows(nested_method, parent_objects=[{"id": "cus_a"}, {"id": "cus_b"}])

        assert seen_customers == ["cus_a", "cus_b"]
        assert {row["customer"] for row in rows} == {"cus_a", "cus_b"}


def _invoice(invoice_id: Optional[str], has_more: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        id=invoice_id, lines=SimpleNamespace(has_more=has_more, data=[{"id": "embedded"}], url="orig")
    )


class _FakeInvoicePage:
    def __init__(self, data: list[SimpleNamespace], next_page: "Optional[_FakeInvoicePage]" = None) -> None:
        self.data = data
        self._next = next_page

    @property
    def is_empty(self) -> bool:
        return not self.data

    def next_page(self) -> "_FakeInvoicePage":
        return self._next if self._next is not None else _FakeInvoicePage([])


class TestInvoiceListWithAllLines:
    def test_expands_lines_across_pages_in_list_order(self):
        pages = _FakeInvoicePage(
            [_invoice("in_1"), _invoice("in_2", has_more=False), _invoice(None)],
            next_page=_FakeInvoicePage([_invoice("in_3")]),
        )
        client = MagicMock()
        client.invoices.list.return_value = pages
        client.invoices.line_items.list.side_effect = lambda invoice=None, params=None: _list_object(
            [{"id": f"il_{invoice}_a"}, {"id": f"il_{invoice}_b"}]
        )

        result = list(
            InvoiceListWithAllLines(
                params={}, logger=MagicMock(), client_factory=lambda _throttled: client
            ).auto_paging_iter()
        )

        assert [inv.id for inv in result] == ["in_1", "in_2", "in_3"]
        assert result[0].lines.data == [{"id": "il_in_1_a"}, {"id": "il_in_1_b"}]
        assert result[0].lines.has_more is False
        assert result[1].lines.data == [{"id": "embedded"}]
        assert result[2].lines.data == [{"id": "il_in_3_a"}, {"id": "il_in_3_b"}]

    def test_line_fetches_run_with_the_callers_context(self):
        label: contextvars.ContextVar[str] = contextvars.ContextVar("label")
        label.set("job-42")
        seen = []

        def line_items_list(invoice=None, params=None):
            seen.append(label.get(None))
            return _list_object([{"id": "il_1"}])

        client = MagicMock()
        client.invoices.list.return_value = _FakeInvoicePage([_invoice("in_1"), _invoice("in_2")])
        client.invoices.line_items.list.side_effect = line_items_list

        list(
            InvoiceListWithAllLines(
                params={}, logger=MagicMock(), client_factory=lambda _throttled: client
            ).auto_paging_iter()
        )

        assert seen == ["job-42", "job-42"]

    def test_line_fetches_overlap_across_workers_on_their_own_clients(self):
        first_started = threading.Event()
        second_finished = threading.Event()
        threads_by_client: dict[int, set[int]] = {}

        def make_client(_throttled: RateLimitCallback) -> MagicMock:
            client = MagicMock()

            def line_items_list(invoice=None, params=None):
                threads_by_client.setdefault(id(client), set()).add(threading.get_ident())
                if invoice == "in_1":
                    first_started.set()
                    assert second_finished.wait(2), "the second fetch never ran while the first was in flight"
                else:
                    first_started.wait(2)
                    second_finished.set()
                return _list_object([{"id": f"il_{invoice}"}])

            client.invoices.list.return_value = _FakeInvoicePage([_invoice("in_1"), _invoice("in_2")])
            client.invoices.line_items.list.side_effect = line_items_list
            return client

        result = list(
            InvoiceListWithAllLines(
                params={}, logger=MagicMock(), client_factory=make_client, concurrency=2
            ).auto_paging_iter()
        )

        assert [inv.lines.data for inv in result] == [[{"id": "il_in_1"}], [{"id": "il_in_2"}]]
        assert len(threads_by_client) == 2
        assert all(len(threads) == 1 for threads in threads_by_client.values())

    def test_skips_lines_for_invoice_deleted_mid_sync(self):
        def line_items_list(invoice=None, params=None):
            if invoice == "in_gone":
                raise stripe_lib.InvalidRequestError(
                    f"No such invoice: '{invoice}'", "invoice", code="resource_missing", http_status=404
                )
            return _list_object([{"id": "il_1"}])

        client = MagicMock()
        client.invoices.list.return_value = _FakeInvoicePage([_invoice("in_gone"), _invoice("in_ok")])
        client.invoices.line_items.list.side_effect = line_items_list

        result = list(
            InvoiceListWithAllLines(
                params={}, logger=MagicMock(), client_factory=lambda _throttled: client
            ).auto_paging_iter()
        )

        assert [inv.id for inv in result] == ["in_gone", "in_ok"]
        # The deleted invoice keeps its original (incomplete) lines rather than crashing the sync.
        assert result[0].lines.has_more is True
        # The still-existing invoice gets its lines fully expanded.
        assert result[1].lines.has_more is False
        assert result[1].lines.data == [{"id": "il_1"}]

    def test_other_invalid_request_errors_still_raise(self):
        def line_items_list(invoice=None, params=None):
            raise stripe_lib.InvalidRequestError("Invalid string", "expand", code="parameter_unknown", http_status=400)

        client = MagicMock()
        client.invoices.list.return_value = _FakeInvoicePage([_invoice("in_1")])
        client.invoices.line_items.list.side_effect = line_items_list

        with pytest.raises(stripe_lib.InvalidRequestError):
            list(
                InvoiceListWithAllLines(
                    params={}, logger=MagicMock(), client_factory=lambda _throttled: client
                ).auto_paging_iter()
            )


def test_credit_note_rows_carry_lines_past_the_embedded_page():
    embedded = [{"id": f"cnli_{i}", "object": "credit_note_line_item"} for i in range(10)]
    all_lines = [*embedded, {"id": "cnli_10", "object": "credit_note_line_item"}]

    def script(request: RecordedRequest) -> ScriptedResponse:
        if request.path == "/v1/credit_notes/cn_1/lines":
            return ScriptedResponse(json={"object": "list", "data": all_lines, "has_more": False, "url": request.path})
        lines = {"object": "list", "data": embedded, "has_more": True, "url": "/v1/credit_notes/cn_1/lines"}
        credit_note = {"id": "cn_1", "object": "credit_note", "created": 1700000000, "lines": lines}
        return ScriptedResponse(json={"object": "list", "data": [credit_note], "has_more": False, "url": request.path})

    config = StripeSourceConfig(auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test"))
    result = SourceDriver(StripeSource(), config).run(CREDIT_NOTE_RESOURCE_NAME, script)

    assert result.raised is None
    rows = [row for table in result.rows for row in table.to_pylist()]
    lines_column = orjson.loads(rows[0]["lines"])
    assert [line["id"] for line in lines_column["data"]] == [line["id"] for line in all_lines]
    assert lines_column["has_more"] is False


def _line_item_parents_api(
    parent_path: str, parents: list[tuple[str, list[str], bool]]
) -> Callable[[RecordedRequest], ScriptedResponse]:
    """A paged parent listing (one parent per page) whose parents embed up to 10 of their lines.

    Each parent is `(id, line_ids, truncated)`; a truncated parent embeds its first 10 lines and
    serves the rest from its `/lines` endpoint.
    """
    lines_of = {parent_id: [{"id": line_id, "object": "line_item"} for line_id in ids] for parent_id, ids, _ in parents}

    def respond(request: RecordedRequest) -> ScriptedResponse:
        if request.path.endswith("/lines"):
            parent_id = request.path.split("/")[-2]
            return ScriptedResponse(
                json={"object": "list", "data": lines_of[parent_id], "has_more": False, "url": request.path}
            )
        ids = [parent_id for parent_id, _, _ in parents]
        starting_after = request.param("starting_after")
        index = ids.index(starting_after) + 1 if starting_after is not None else 0
        parent_id, _, truncated = parents[index]
        embedded = lines_of[parent_id][:10] if truncated else lines_of[parent_id]
        parent = {
            "id": parent_id,
            "created": 1700000000,
            "lines": {
                "object": "list",
                "data": embedded,
                "has_more": truncated,
                "url": f"{parent_path}/{parent_id}/lines",
            },
        }
        return ScriptedResponse(
            json={"object": "list", "data": [parent], "has_more": index + 1 < len(parents), "url": parent_path}
        )

    return respond


class TestLineItemTables:
    def _run(self, endpoint: str, parents: list[tuple[str, list[str], bool]], resume_state: Any = None) -> DriveResult:
        parent_path = "/v1/invoices" if endpoint == INVOICE_LINE_ITEM_RESOURCE_NAME else "/v1/credit_notes"
        config = StripeSourceConfig(
            auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test")
        )
        return SourceDriver(StripeSource(), config).run(
            endpoint, _line_item_parents_api(parent_path, parents), resume_state=resume_state
        )

    @parameterized.expand(
        [
            (INVOICE_LINE_ITEM_RESOURCE_NAME, "invoice", "/v1/invoices"),
            (CREDIT_NOTE_LINE_ITEM_RESOURCE_NAME, "credit_note", "/v1/credit_notes"),
        ]
    )
    def test_reads_every_line_and_calls_lines_only_for_truncated_parents(
        self, endpoint: str, parent_column: str, parent_path: str
    ) -> None:
        long_lines = [f"l_a_{i}" for i in range(12)]
        result = self._run(endpoint, [("p_a", long_lines, True), ("p_b", ["l_b_0"], False), ("p_c", [], False)])

        assert result.raised is None
        rows = [row for table in result.rows for row in table.to_pylist()]
        assert [(row[parent_column], row["id"]) for row in rows] == [
            *[("p_a", line_id) for line_id in long_lines],
            ("p_b", "l_b_0"),
        ]
        assert [path for path in result.paths if path.endswith("/lines")] == [f"{parent_path}/p_a/lines"]

    @parameterized.expand(
        [
            ("cursor_inside_parent", "l_a_1", ["l_a_2", "l_a_3"]),
            ("cursor_line_gone", "l_a_gone", ["l_a_0", "l_a_1", "l_a_2", "l_a_3"]),
        ]
    )
    def test_resume_inside_a_parent_continues_after_the_saved_line(
        self, _name: str, nested_starting_after: str, expected_first_parent_lines: list[str]
    ) -> None:
        resume = stripe_module.StripeResumeConfig(nested_parent_id="p_a", nested_starting_after=nested_starting_after)
        result = self._run(
            INVOICE_LINE_ITEM_RESOURCE_NAME,
            [("p_a", [f"l_a_{i}" for i in range(4)], False), ("p_b", ["l_b_0"], False)],
            resume_state=resume,
        )

        assert result.raised is None
        rows = [row for table in result.rows for row in table.to_pylist()]
        assert [row["id"] for row in rows] == [*expected_first_parent_lines, "l_b_0"]


@parameterized.expand([(INVOICE_RESOURCE_NAME,), (CREDIT_NOTE_RESOURCE_NAME,)])
def test_first_page_error_of_a_line_expanding_listing_is_cleaned(endpoint):
    redacted = "rk_live_" + "*" * 80 + "abcd"
    message = f"The provided key '{redacted}' does not have the required permissions for this endpoint"
    forbidden = ScriptedResponse(status=403, json={"error": {"type": "invalid_request_error", "message": message}})

    config = StripeSourceConfig(auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test"))
    result = SourceDriver(StripeSource(), config).run(endpoint, [forbidden])

    assert isinstance(result.raised, stripe_lib.PermissionError)
    assert "rk_live_***abcd" in str(result.raised)


@parameterized.expand([("switch_off", False, ["cus_credit"]), ("switch_on", True, ["cus_credit", "cus_zero"])])
def test_balance_history_switch_decides_which_customers_are_swept(_name, enabled, expected_customers):
    def script(request: RecordedRequest) -> ScriptedResponse:
        if request.path == "/v1/customers":
            customers = [{"id": "cus_zero", "balance": 0}, {"id": "cus_credit", "balance": -500}]
            return ScriptedResponse(json={"object": "list", "data": customers, "has_more": False, "url": request.path})
        customer = request.path.split("/")[3]
        transaction = {"id": f"cbtxn_{customer}", "object": "customer_balance_transaction", "created": 1700000000}
        return ScriptedResponse(json={"object": "list", "data": [transaction], "has_more": False, "url": request.path})

    config = StripeSourceConfig(
        auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test"),
        balance_history_all_customers=StripeBalanceHistoryAllCustomersConfig(enabled=enabled),
    )
    result = SourceDriver(StripeSource(), config).run(CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME, script)

    assert result.raised is None
    rows = [row for table in result.rows for row in table.to_pylist()]
    assert sorted(row["customer"] for row in rows) == expected_customers


_HAS_PAYMENT_METHOD_EXPAND = "data.has_payment_method"
_EXPAND_REFUSED = ScriptedResponse(
    status=400,
    json={
        "error": {
            "type": "invalid_request_error",
            "message": "This property cannot be included (data.has_payment_method)",
        }
    },
)


def _payment_method_api(
    customer_pages: list[list[dict[str, Any]]],
    refuse_expand_on_page: Optional[int] = None,
    error: Optional[ScriptedResponse] = None,
) -> Callable[[RecordedRequest], ScriptedResponse]:
    """A Stripe account whose customer listing serves `has_payment_method` only on an expand request.

    `refuse_expand_on_page` answers an expand request for that page with Stripe's refusal, the way an
    account without access, or one whose access Stripe removed mid-sweep, is answered."""
    customers = [customer for page in customer_pages for customer in page]
    page_starts: dict[str | None, int] = {None: 0}
    page_starts.update({customer_pages[i - 1][-1]["id"]: i for i in range(1, len(customer_pages))})

    def respond(request: RecordedRequest) -> ScriptedResponse:
        if request.path == "/v1/customers":
            page_index = page_starts[request.param("starting_after")]
            expanded = request.param("expand[]") == _HAS_PAYMENT_METHOD_EXPAND
            if expanded and page_index == refuse_expand_on_page:
                return error or _EXPAND_REFUSED
            page = [
                {k: v for k, v in customer.items() if expanded or k != "has_payment_method"}
                for customer in customer_pages[page_index]
            ]
            has_more = page_index < len(customer_pages) - 1
            return ScriptedResponse(json={"object": "list", "data": page, "has_more": has_more, "url": request.path})
        customer_id = request.path.split("/")[3]
        attached = next(c for c in customers if c["id"] == customer_id).get("has_payment_method") is not False
        payment_methods = (
            [{"id": f"pm_{customer_id}", "object": "payment_method", "created": 1700000000, "customer": customer_id}]
            if attached
            else []
        )
        return ScriptedResponse(
            json={"object": "list", "data": payment_methods, "has_more": False, "url": request.path}
        )

    return respond


_CUSTOMERS_WITH_SIGNAL: list[list[dict[str, Any]]] = [
    [
        {"id": "cus_none", "has_payment_method": False},
        {"id": "cus_card", "has_payment_method": True},
    ],
    [
        {"id": "cus_unknown"},
        {"id": "cus_none_2", "has_payment_method": False},
    ],
]


class TestPaymentMethodSweepHasPaymentMethodExpand:
    def _run(self, endpoint: str, script: Any, flag_on: bool = True) -> tuple[DriveResult, MagicMock]:
        config = StripeSourceConfig(
            auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test")
        )
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.is_team_flag_enabled",
            return_value=flag_on,
        ) as flag:
            return SourceDriver(StripeSource(), config).run(endpoint, script), flag

    @staticmethod
    def _swept_customers(result: DriveResult) -> list[str]:
        return [path.split("/")[3] for path in result.paths if path.endswith("/payment_methods")]

    @staticmethod
    def _customer_list_expands(result: DriveResult) -> list[str | None]:
        return [request.param("expand[]") for request in result.requests if request.path == "/v1/customers"]

    @parameterized.expand([(CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME,), (CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME,)])
    def test_granted_account_skips_customers_without_payment_methods(self, endpoint):
        result, _ = self._run(endpoint, _payment_method_api(_CUSTOMERS_WITH_SIGNAL))

        assert result.raised is None
        assert self._swept_customers(result) == ["cus_card", "cus_unknown"]
        assert self._customer_list_expands(result) == [_HAS_PAYMENT_METHOD_EXPAND, _HAS_PAYMENT_METHOD_EXPAND]
        rows = [row for table in result.rows for row in table.to_pylist()]
        assert sorted(row["customer"] for row in rows) == ["cus_card", "cus_unknown"]
        assert all("has_payment_method" not in row for row in rows)

    @parameterized.expand(
        [
            # An account without access is refused on the first page.
            ("refused_on_first_page", 0, [None, "cus_card"], ["cus_none", "cus_card", "cus_unknown", "cus_none_2"]),
            # Stripe removed the account's access after the first page. The listing continues after
            # the last customer it handed over, and the first page keeps its skips.
            ("refused_mid_sweep", 1, ["cus_card"], ["cus_card", "cus_unknown", "cus_none_2"]),
        ]
    )
    def test_refused_expand_falls_back_to_sweeping_every_customer(
        self, _name, refused_page, relist_cursors, expected_swept
    ):
        result, _ = self._run(
            CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME,
            _payment_method_api(_CUSTOMERS_WITH_SIGNAL, refuse_expand_on_page=refused_page),
        )

        assert result.raised is None
        listings = [request for request in result.requests if request.path == "/v1/customers"]
        relists = listings[refused_page + 1 :]
        assert [request.param("expand[]") for request in listings[: refused_page + 1]] == [
            _HAS_PAYMENT_METHOD_EXPAND
        ] * (refused_page + 1)
        assert [(request.param("expand[]"), request.param("starting_after")) for request in relists] == [
            (None, cursor) for cursor in relist_cursors
        ]
        assert self._swept_customers(result) == expected_swept

    def test_other_customer_list_errors_still_fail_the_sync(self):
        error = ScriptedResponse(
            status=400, json={"error": {"type": "invalid_request_error", "message": "Invalid limit"}}
        )
        result, _ = self._run(
            CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME,
            _payment_method_api(_CUSTOMERS_WITH_SIGNAL, refuse_expand_on_page=0, error=error),
        )

        assert isinstance(result.raised, stripe_lib.InvalidRequestError)
        assert len([path for path in result.paths if path == "/v1/customers"]) == 1

    def test_flag_off_sends_no_expand_and_sweeps_every_customer(self):
        result, _ = self._run(CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME, _payment_method_api(_CUSTOMERS_WITH_SIGNAL), False)

        assert result.raised is None
        assert self._customer_list_expands(result) == [None, None]
        assert self._swept_customers(result) == ["cus_none", "cus_card", "cus_unknown", "cus_none_2"]

    def test_other_tables_skip_the_flag_check(self):
        _, flag = self._run(CHARGE_RESOURCE_NAME, _stripe_list_api([{"id": "ch_1", "created": NOW}], "created"))

        flag.assert_not_called()


class TestScrubClientSecrets:
    @parameterized.expand(
        [
            # PaymentIntent / SetupIntent expose client_secret at the top level.
            (
                {"id": "pi_1", "client_secret": "pi_1_secret_abc", "amount": 500},
                {"id": "pi_1", "amount": 500},
            ),
            # A Checkout Session nests the flow's client_secret alongside other fields.
            (
                {"id": "cs_1", "client_secret": "cs_1_secret", "url": "https://checkout"},
                {"id": "cs_1", "url": "https://checkout"},
            ),
            # Event objects embed a full copy of the resource under data.object AND the pre-change
            # values under data.previous_attributes — both must be scrubbed.
            (
                {
                    "id": "evt_1",
                    "type": "payment_intent.succeeded",
                    "data": {
                        "object": {"id": "pi_2", "client_secret": "pi_2_secret", "status": "succeeded"},
                        "previous_attributes": {"client_secret": "pi_2_secret", "status": "processing"},
                    },
                },
                {
                    "id": "evt_1",
                    "type": "payment_intent.succeeded",
                    "data": {
                        "object": {"id": "pi_2", "status": "succeeded"},
                        "previous_attributes": {"status": "processing"},
                    },
                },
            ),
            # Secrets buried inside a list are reached too.
            (
                {"id": "obj_1", "items": [{"client_secret": "leak", "keep": 1}]},
                {"id": "obj_1", "items": [{"keep": 1}]},
            ),
            # Nothing to scrub — the object passes through unchanged.
            (
                {"id": "cus_1", "email": "a@b.com"},
                {"id": "cus_1", "email": "a@b.com"},
            ),
        ]
    )
    def test_removes_client_secret_everywhere(self, obj, expected):
        assert _scrub_client_secrets(obj) == expected

    def test_get_rows_scrubs_client_secret_from_flat_resource(self):
        # Wiring guard: PaymentIntent/SetupIntent/CheckoutSession rows flow through the flat get_rows
        # path, so a dropped scrub there would persist the secret to the warehouse table.
        objects = [{"id": "pi_1", "created": 1700000000, "client_secret": "pi_1_secret_abc", "amount": 500}]
        resource = StripeResource(method=lambda params: cast(ListObject[Any], _FakeStripeList(objects)))
        resumable_source_manager = MagicMock()
        resumable_source_manager.can_resume.return_value = False

        with patch.object(stripe_module, "_build_resources", return_value={PAYMENT_INTENT_RESOURCE_NAME: resource}):
            tables = list(
                get_rows(
                    api_key="sk_test_123",
                    endpoint=PAYMENT_INTENT_RESOURCE_NAME,
                    account_id=None,
                    db_incremental_field_last_value=None,
                    db_incremental_field_earliest_value=None,
                    logger=MagicMock(),
                    resumable_source_manager=resumable_source_manager,
                    api_version=STRIPE_API_VERSION_ACACIA,
                )
            )

        rows = [row for table in tables for row in table.to_pylist()]
        assert rows == [{"id": "pi_1", "created": 1700000000, "amount": 500}]


class TestSubscriptionPageSize:
    def test_build_resources_caps_subscription_page_size(self):
        # Subscriptions expand discounts at two levels, so a full DEFAULT_LIMIT page can grow past the
        # size that transfers intact and arrives truncated mid-stream. The endpoint must request a
        # smaller page than the default to keep each response transferable.
        resources = stripe_module._build_resources(MagicMock(), logger=None)

        subscription = resources[SUBSCRIPTION_RESOURCE_NAME]
        assert subscription.params["limit"] == SUBSCRIPTION_PAGE_LIMIT
        assert SUBSCRIPTION_PAGE_LIMIT < stripe_module.DEFAULT_LIMIT

    def test_get_rows_sends_resource_limit_over_default(self):
        # A resource's own `limit` must win over DEFAULT_LIMIT in the merged params — otherwise the
        # reduced subscription page size would be clobbered back up to 100.
        captured: dict = {}

        def capturing_list(params):
            captured.update(params)
            return _FakeStripeList([])

        resource = StripeResource(method=capturing_list, params={"limit": SUBSCRIPTION_PAGE_LIMIT})
        resumable_source_manager = MagicMock()
        resumable_source_manager.can_resume.return_value = False

        with patch.object(stripe_module, "_build_resources", return_value={SUBSCRIPTION_RESOURCE_NAME: resource}):
            list(
                get_rows(
                    api_key="sk_test_123",
                    endpoint=SUBSCRIPTION_RESOURCE_NAME,
                    account_id=None,
                    db_incremental_field_last_value=None,
                    db_incremental_field_earliest_value=None,
                    logger=MagicMock(),
                    resumable_source_manager=resumable_source_manager,
                    api_version=STRIPE_API_VERSION_ACACIA,
                )
            )

        assert captured["limit"] == SUBSCRIPTION_PAGE_LIMIT


class TestStripeBatcherDrainsSplitChunks:
    def test_flat_resource_drains_all_split_chunks_per_batch(self):
        # A single batch() can split a flushed buffer into several ready chunks (large rows over the
        # per-table byte cap). get_rows must drain every chunk before batching the next object,
        # otherwise the following batch() raises "Batcher already has a table ready to yield."
        objects = [{"id": f"ch_{i}", "description": "x" * 10} for i in range(6)]
        resource = StripeResource(method=lambda params: cast(ListObject[Any], _FakeStripeList(objects)))

        resumable_source_manager = MagicMock()
        resumable_source_manager.can_resume.return_value = False

        # Tiny caps force every 2-row buffer flush to split into single-row chunks.
        splitting_batcher = functools.partial(stripe_module.Batcher, max_table_bytes=1, max_column_offset_bytes=1)

        with (
            patch.object(stripe_module, "StripeClient"),
            patch.object(stripe_module, "STRIPE_CHUNK_SIZE", 2),
            patch.object(stripe_module, "Batcher", splitting_batcher),
            patch.object(stripe_module, "_build_resources", return_value={"charge": resource}),
        ):
            rows: list[dict] = []
            for table in get_rows(
                api_key="sk_test_123",
                endpoint="charge",
                account_id=None,
                db_incremental_field_last_value=None,
                db_incremental_field_earliest_value=None,
                logger=MagicMock(),
                resumable_source_manager=resumable_source_manager,
                api_version=STRIPE_API_VERSION_ACACIA,
            ):
                rows.extend(table.to_pylist())

        assert [row["id"] for row in rows] == [f"ch_{i}" for i in range(6)]

    def test_nested_resource_drains_all_split_chunks_per_batch(self):
        nested_objects = [{"id": f"cbt_{i}", "amount": 100, "note": "y" * 10} for i in range(6)]

        def nested_method(customer=None, params=None):
            return _list_object(nested_objects)

        splitting_batcher = functools.partial(stripe_module.Batcher, max_table_bytes=1, max_column_offset_bytes=1)

        with (
            patch.object(stripe_module, "STRIPE_CHUNK_SIZE", 2),
            patch.object(stripe_module, "Batcher", splitting_batcher),
        ):
            rows = _run_nested_get_rows(nested_method, parent_objects=[{"id": "cus_1"}])

        assert [row["id"] for row in rows] == [f"cbt_{i}" for i in range(6)]

    def test_final_incomplete_chunk_drain_splits(self):
        # The final drain takes a different path: get_table() flushes the leftover buffer and can
        # itself produce multiple chunks. A large chunk_size keeps every row in the buffer until the
        # end, so all rows go through that final drain — which must drain every split chunk.
        objects = [{"id": f"ch_{i}", "description": "z" * 10} for i in range(4)]
        resource = StripeResource(method=lambda params: cast(ListObject[Any], _FakeStripeList(objects)))

        resumable_source_manager = MagicMock()
        resumable_source_manager.can_resume.return_value = False

        splitting_batcher = functools.partial(stripe_module.Batcher, max_table_bytes=1, max_column_offset_bytes=1)

        with (
            patch.object(stripe_module, "StripeClient"),
            patch.object(stripe_module, "STRIPE_CHUNK_SIZE", 100),
            patch.object(stripe_module, "Batcher", splitting_batcher),
            patch.object(stripe_module, "_build_resources", return_value={"charge": resource}),
        ):
            rows: list[dict] = []
            for table in get_rows(
                api_key="sk_test_123",
                endpoint="charge",
                account_id=None,
                db_incremental_field_last_value=None,
                db_incremental_field_earliest_value=None,
                logger=MagicMock(),
                resumable_source_manager=resumable_source_manager,
                api_version=STRIPE_API_VERSION_ACACIA,
            ):
                rows.extend(table.to_pylist())

        assert [row["id"] for row in rows] == [f"ch_{i}" for i in range(4)]


class TestCustomerMightHaveBalanceTransactions:
    @pytest.mark.parametrize(
        "customer,expected",
        [
            ({"balance": 0}, False),
            ({"balance": -500}, True),
            ({"balance": 1500}, True),
            # Missing balance is an unexpected payload shape — fetch rather than silently drop data.
            ({}, True),
            ({"balance": None}, True),
        ],
    )
    def test_predicate(self, customer, expected):
        assert stripe_module._customer_might_have_balance_transactions(customer) is expected


class TestWebhookEventMapping:
    def test_customer_balance_transaction_has_no_webhook_event(self):
        # Customer balance transactions have no Stripe webhook event, so the resource must not be in
        # the event map — otherwise we'd subscribe the source webhook to unrelated events.
        assert CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME not in RESOURCE_TO_STRIPE_WEBHOOK_EVENT

    def test_billing_alert_events_not_subscribed(self):
        # Narrowed from a blanket "no billing.* events" assertion now that BillingMeter,
        # BillingCreditGrant and BillingCreditBalanceTransaction are real tables. The original bug
        # it guards against was subscribing to billing.* events nothing could consume, and
        # billing.alert.* is the remaining example: there is no BillingAlert table.
        subscribed = _all_known_webhook_events()
        assert not any(e.startswith("billing.alert.") for e in subscribed)
        assert any(e.startswith("billing.meter.") for e in subscribed)

    def test_every_subscribed_event_can_populate_a_table(self):
        # The general form of the bug above: an event the endpoint subscribes to but whose object
        # type no table claims is pure inbound traffic the HogFunction drops. Each subscribed event
        # must be prefixed by a resource that also has a routing entry.
        routable_prefixes = {
            RESOURCE_TO_STRIPE_WEBHOOK_EVENT[resource]
            for resource in RESOURCE_TO_STRIPE_WEBHOOK_EVENT
            if resource in RESOURCE_TO_STRIPE_OBJECT_TYPE
        }
        unroutable = [
            event
            for event in _all_known_webhook_events()
            if not any(event.startswith(f"{prefix}.") for prefix in routable_prefixes)
        ]
        assert unroutable == []

    def test_payment_method_events_still_subscribed(self):
        # CustomerPaymentMethod keeps its mapping, so payment_method.* events stay subscribed.
        assert RESOURCE_TO_STRIPE_WEBHOOK_EVENT[CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME] == "payment_method"
        assert any(e.startswith("payment_method.") for e in _all_known_webhook_events())

    @parameterized.expand(
        [
            (PAYMENT_INTENT_RESOURCE_NAME, "payment_intent", "payment_intent"),
            (CHECKOUT_SESSION_RESOURCE_NAME, "checkout.session", "checkout.session"),
            (SUBSCRIPTION_SCHEDULE_RESOURCE_NAME, "subscription_schedule", "subscription_schedule"),
            (PROMOTION_CODE_RESOURCE_NAME, "promotion_code", "promotion_code"),
            (PLAN_RESOURCE_NAME, "plan", "plan"),
            (TAX_RATE_RESOURCE_NAME, "tax_rate", "tax_rate"),
            # Event prefix and object type diverge for this one.
            (TAX_ID_RESOURCE_NAME, "customer.tax_id", "tax_id"),
            (QUOTE_RESOURCE_NAME, "quote", "quote"),
            (BILLING_METER_RESOURCE_NAME, "billing.meter", "billing.meter"),
            (BILLING_CREDIT_GRANT_RESOURCE_NAME, "billing.credit_grant", "billing.credit_grant"),
            (
                BILLING_CREDIT_BALANCE_TRANSACTION_RESOURCE_NAME,
                "billing.credit_balance_transaction",
                "billing.credit_balance_transaction",
            ),
            (INVOICE_PAYMENT_RESOURCE_NAME, "invoice_payment", "invoice_payment"),
            (SETUP_INTENT_RESOURCE_NAME, "setup_intent", "setup_intent"),
            (PAYMENT_LINK_RESOURCE_NAME, "payment_link", "payment_link"),
            (TRANSFER_RESOURCE_NAME, "transfer", "transfer"),
            (APPLICATION_FEE_RESOURCE_NAME, "application_fee", "application_fee"),
            (TOPUP_RESOURCE_NAME, "topup", "topup"),
            (REVIEW_RESOURCE_NAME, "review", "review"),
            (EARLY_FRAUD_WARNING_RESOURCE_NAME, "radar.early_fraud_warning", "radar.early_fraud_warning"),
        ]
    )
    def test_new_resource_is_webhook_routable(self, resource: str, event_prefix: str, object_type: str) -> None:
        # Both halves are needed: the event map drives what the endpoint subscribes to, the object
        # map drives where the HogFunction writes the payload. One without the other is a no-op.
        assert RESOURCE_TO_STRIPE_WEBHOOK_EVENT[resource] == event_prefix
        assert RESOURCE_TO_STRIPE_OBJECT_TYPE[resource] == object_type
        assert any(e.startswith(f"{event_prefix}.") for e in _all_known_webhook_events())

    @parameterized.expand(
        [
            (BALANCE_TRANSACTION_RESOURCE_NAME,),
            (SUBSCRIPTION_ITEM_RESOURCE_NAME,),
            (SETUP_ATTEMPT_RESOURCE_NAME,),
            (SHIPPING_RATE_RESOURCE_NAME,),
            (EVENT_RESOURCE_NAME,),
            (BILLING_CREDIT_BALANCE_SUMMARY_RESOURCE_NAME,),
            (ENTITLEMENTS_FEATURE_RESOURCE_NAME,),
            (ENTITLEMENTS_ACTIVE_ENTITLEMENT_RESOURCE_NAME,),
            (INVOICE_LINE_ITEM_RESOURCE_NAME,),
            (CREDIT_NOTE_LINE_ITEM_RESOURCE_NAME,),
            # Our endpoint is not a Connect endpoint, so `account.*` events would only ever carry the
            # platform's own account, never the connected accounts this table lists.
            (ACCOUNT_RESOURCE_NAME,),
        ]
    )
    def test_resource_without_stripe_event_stays_api_sweep_only(self, resource: str) -> None:
        # Stripe emits no event carrying these objects, so mapping them would only subscribe the
        # endpoint to traffic that can never populate the table.
        assert resource not in RESOURCE_TO_STRIPE_WEBHOOK_EVENT
        assert resource not in RESOURCE_TO_STRIPE_OBJECT_TYPE


class TestWebhookOnlyResponseWiring:
    def _make_manager(self, enabled: bool) -> MagicMock:
        manager = MagicMock(spec=WebhookSourceManager)
        manager.webhook_enabled = mock.AsyncMock(return_value=enabled)
        return manager

    def _source(self, endpoint: str, manager: MagicMock) -> Any:
        return stripe_module.stripe_source(
            api_key="sk_test_123",
            account_id=None,
            endpoint=endpoint,
            db_incremental_field_last_value=None,
            db_incremental_field_earliest_value=None,
            logger=MagicMock(adebug=mock.AsyncMock()),
            resumable_source_manager=MagicMock(can_resume=MagicMock(return_value=False)),
            webhook_source_manager=manager,
            api_version=STRIPE_API_VERSION_ACACIA,
        )

    def test_discount_response_is_webhook_only(self) -> None:
        # Discount has no list endpoint, so its SourceResponse must carry webhook_only=True —
        # otherwise a re-enable reset wipes the table with no poll able to rebuild it (data loss).
        manager = self._make_manager(enabled=False)
        response = self._source(DISCOUNT_RESOURCE_NAME, manager)
        assert response.webhook_only is True
        manager.webhook_enabled.assert_awaited_once_with(webhook_only=True)

    def test_pollable_response_is_not_webhook_only(self) -> None:
        manager = self._make_manager(enabled=False)
        response = self._source(CUSTOMER_RESOURCE_NAME, manager)
        assert response.webhook_only is False
        manager.webhook_enabled.assert_awaited_once_with(webhook_only=False)

    @parameterized.expand(
        [
            ("listing_without_cursor", CUSTOMER_RESOURCE_NAME, False, True, False, None, "full_refresh"),
            ("incremental_without_value", CUSTOMER_RESOURCE_NAME, False, True, True, None, "full_refresh"),
            ("cursor_poll", CUSTOMER_RESOURCE_NAME, False, True, True, 1700000000, "incremental"),
            (
                "nested_lists_every_parent",
                CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME,
                False,
                True,
                True,
                1700000000,
                "full_refresh",
            ),
            ("webhook_only_endpoint", DISCOUNT_RESOURCE_NAME, False, True, False, None, None),
            ("webhook_present_or_poll_by_design", CUSTOMER_RESOURCE_NAME, False, False, False, None, None),
            ("webhook_active", CUSTOMER_RESOURCE_NAME, True, False, False, None, None),
        ]
    )
    def test_records_webhook_fallback(
        self,
        _name: str,
        endpoint: str,
        enabled: bool,
        webhook_missing: bool,
        should_use_incremental_field: bool,
        last_value: int | None,
        expected: str | None,
    ) -> None:
        manager = self._make_manager(enabled=enabled)
        manager.webhook_missing = webhook_missing
        stripe_module.stripe_source(
            api_key="sk_test_123",
            account_id=None,
            endpoint=endpoint,
            db_incremental_field_last_value=last_value,
            db_incremental_field_earliest_value=last_value,
            logger=MagicMock(adebug=mock.AsyncMock()),
            resumable_source_manager=MagicMock(can_resume=MagicMock(return_value=False)),
            webhook_source_manager=manager,
            api_version=STRIPE_API_VERSION_ACACIA,
            should_use_incremental_field=should_use_incremental_field,
        )
        if expected is None:
            manager.record_webhook_fallback.assert_not_awaited()
        else:
            manager.record_webhook_fallback.assert_awaited_once_with(expected)

    def test_discount_partitions_on_start_not_created(self) -> None:
        # Discount objects carry `start`/`end`, not `created`. If the incremental-field entry is
        # dropped the partition key falls back to "created" and the Delta partitioner KeyErrors on
        # the first real customer.discount.* webhook event, failing the whole sync.
        manager = self._make_manager(enabled=True)
        response = self._source(DISCOUNT_RESOURCE_NAME, manager)
        assert response.partition_keys == ["start"]


def _event_row(
    event_id: str, event_type: str, created: int, obj: dict, previous_attributes: dict | None = None
) -> dict[str, Any]:
    data: dict[str, Any] = {"object": obj}
    if previous_attributes is not None:
        data["previous_attributes"] = previous_attributes
    return {"id": event_id, "object": "event", "type": event_type, "created": created, "data": data}


class TestCustomerPaymentMethodHistory:
    def _make_manager(self, enabled: bool) -> MagicMock:
        manager = MagicMock(spec=WebhookSourceManager)
        manager.webhook_enabled = mock.AsyncMock(return_value=enabled)
        return manager

    def _source(self, endpoint: str, manager: MagicMock) -> Any:
        return stripe_module.stripe_source(
            api_key="sk_test_123",
            account_id=None,
            endpoint=endpoint,
            db_incremental_field_last_value=None,
            db_incremental_field_earliest_value=None,
            logger=MagicMock(adebug=mock.AsyncMock()),
            resumable_source_manager=MagicMock(can_resume=MagicMock(return_value=False)),
            webhook_source_manager=manager,
            api_version=STRIPE_API_VERSION_ACACIA,
        )

    @parameterized.expand(
        [
            # History must stay opt-in (should_sync_default=False, or one-shot setup force-enables
            # a per-customer sweep) and webhook-sync-only (webhook_only=True, or the UI offers full
            # refresh, which truncates the captured history on every scheduled run).
            (CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME, True, False),
            # The existing upsert table must keep its behavior — the history flags must not leak.
            (CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME, False, True),
        ]
    )
    def test_schema_flags(self, endpoint: str, webhook_only: bool, should_sync_default: bool) -> None:
        source = StripeSource()
        config = StripeSourceConfig(
            auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test_123")
        )
        schema = next(s for s in source.get_schemas(config, team_id=1) if s.name == endpoint)
        assert schema.webhook_only is webhook_only
        assert schema.should_sync_default is should_sync_default
        assert schema.supports_webhooks is True
        assert schema.supports_incremental is False
        assert schema.supports_append is False

    def test_history_mapping_key_cannot_collide_with_object_routing(self) -> None:
        # schema_mapping routes one schema per key. If the history table resolved to the bare
        # "payment_method" key, whichever schema registered last would silently steal the other's
        # events — so it must use the suffixed key, and that key must not equal any object type.
        source = StripeSource()
        assert (
            source.webhook_mapping_key(CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME)
            == PAYMENT_METHOD_HISTORY_MAPPING_KEY
        )
        assert source.webhook_mapping_key(CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME) == "payment_method"
        assert PAYMENT_METHOD_HISTORY_MAPPING_KEY not in RESOURCE_TO_STRIPE_OBJECT_TYPE.values()

    def test_history_response_keys_on_the_observation_and_still_polls(self) -> None:
        # primary_keys=["id"] would collapse a payment method's whole history to one row on merge;
        # webhook_only=True on the response would skip the seed sweep, leaving the table empty
        # until the first webhook event.
        manager = self._make_manager(enabled=False)
        response = self._source(CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME, manager)
        assert response.primary_keys == [HISTORY_EVENT_ID_COLUMN]
        assert response.webhook_only is False
        assert response.partition_keys == ["created"]
        manager.webhook_enabled.assert_awaited_once_with(webhook_only=False)

    @parameterized.expand(
        [
            # The history endpoint must keep both events; the upsert transformer would collapse
            # them to the latest state, silently dropping the intermediate observations the table
            # exists to record.
            (CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME, 2),
            (CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME, 1),
        ]
    )
    def test_webhook_transformer_choice_controls_event_collapsing(self, endpoint: str, expected_rows: int) -> None:
        events = table_from_py_list(
            [
                _event_row(
                    "evt_1",
                    "payment_method.attached",
                    1700000100,
                    {"id": "pm_1", "object": "payment_method", "created": 1700000000, "customer": "cus_1"},
                ),
                _event_row(
                    "evt_2",
                    "payment_method.detached",
                    1700000200,
                    {"id": "pm_1", "object": "payment_method", "created": 1700000000, "customer": None},
                    previous_attributes={"customer": "cus_1"},
                ),
            ]
        )
        manager = self._make_manager(enabled=True)
        response = self._source(endpoint, manager)
        response.items()
        transformer = manager.get_items.call_args.kwargs["table_transformer"]
        assert transformer(events).num_rows == expected_rows

    def test_history_transformer_stamps_observation_columns(self) -> None:
        # The detached event's row must keep the event's identity and the detached-from customer
        # (via previous_attributes) — without them "which customer had this card on file, when?"
        # is unanswerable once the payment method is gone from the live list.
        events = table_from_py_list(
            [
                _event_row(
                    "evt_1",
                    "payment_method.attached",
                    1700000100,
                    {"id": "pm_1", "object": "payment_method", "created": 1700000000, "customer": "cus_1"},
                ),
                _event_row(
                    "evt_2",
                    "payment_method.detached",
                    1700000200,
                    {"id": "pm_1", "object": "payment_method", "created": 1700000000, "customer": None},
                    previous_attributes={"customer": "cus_1"},
                ),
            ]
        )
        rows = {row[HISTORY_EVENT_ID_COLUMN]: row for row in _webhook_history_table_transformer(events).to_pylist()}

        attached = rows["evt_1"]
        assert attached["customer"] == "cus_1"
        assert attached[HISTORY_EVENT_TYPE_COLUMN] == "payment_method.attached"
        assert attached[HISTORY_CAPTURED_AT_COLUMN] == 1700000100
        assert attached[HISTORY_PREVIOUS_ATTRIBUTES_COLUMN] is None

        detached = rows["evt_2"]
        assert detached["customer"] is None
        assert detached[HISTORY_EVENT_TYPE_COLUMN] == "payment_method.detached"
        assert detached[HISTORY_CAPTURED_AT_COLUMN] == 1700000200
        assert orjson.loads(detached[HISTORY_PREVIOUS_ATTRIBUTES_COLUMN]) == {"customer": "cus_1"}

    def test_history_transformer_dedupes_redelivered_events(self) -> None:
        # Stripe redelivers events on retry. Two copies of the same event in one drained batch
        # must land as one row — duplicates on the merge key make every later merge multi-match.
        obj = {"id": "pm_1", "object": "payment_method", "created": 1700000000, "customer": "cus_1"}
        events = table_from_py_list(
            [
                _event_row("evt_1", "payment_method.attached", 1700000100, obj),
                _event_row("evt_1", "payment_method.attached", 1700000100, obj),
            ]
        )
        assert _webhook_history_table_transformer(events).num_rows == 1

    def test_history_transformer_skips_malformed_rows_without_raising(self) -> None:
        # The S3 batch files are only deleted after a successful yield, so a transformer that
        # raises on one malformed payload (only reachable with the signature check bypassed)
        # would replay the same poison batch on every sync, wedging the schema forever.
        events = table_from_py_list(
            [
                # No event id — cannot be keyed.
                {
                    "object": "event",
                    "created": 1700000100,
                    "data": {"object": {"id": "pm_1", "object": "payment_method"}},
                },
                # No object id — cannot be attributed to a payment method.
                _event_row("evt_2", "payment_method.updated", 1700000200, {"object": "payment_method"}),
                _event_row(
                    "evt_3",
                    "payment_method.updated",
                    1700000300,
                    {"id": "pm_1", "object": "payment_method", "created": 1700000000, "customer": "cus_1"},
                ),
            ]
        )
        # The `type` column is present here; drop it to also cover a batch missing a column outright.
        events = events.drop_columns(["type"])
        rows = _webhook_history_table_transformer(events).to_pylist()
        assert [row[HISTORY_EVENT_ID_COLUMN] for row in rows] == ["evt_3"]
        assert rows[0][HISTORY_EVENT_TYPE_COLUMN] is None

    @parameterized.expand(
        [
            (CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME, True),
            (CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME, False),
        ]
    )
    def test_seed_sweep_stamps_snapshot_rows_only_for_history(self, endpoint: str, expect_stamped: bool) -> None:
        # The sweep rows need a stable snapshot key: without it they have no merge key (the
        # table's primary key column would be missing), and a fallback re-sweep would duplicate
        # instead of refresh them. The same sweep feeding CustomerPaymentMethod must stay unstamped.
        def payment_methods_list(customer=None, params=None):
            return _list_object(
                [{"id": f"pm_{customer}", "object": "payment_method", "created": 1700000000, "customer": customer}]
            )

        resumable_source_manager = MagicMock()
        resumable_source_manager.can_resume.return_value = False

        with patch.object(stripe_module, "StripeClient") as client_cls:
            client = client_cls.return_value
            client.customers.list = lambda params: _list_object([{"id": "cus_1"}])
            client.customers.payment_methods.list = payment_methods_list
            rows: list[dict] = []
            for table in get_rows(
                api_key="sk_test_123",
                endpoint=endpoint,
                account_id=None,
                db_incremental_field_last_value=None,
                db_incremental_field_earliest_value=None,
                logger=MagicMock(),
                resumable_source_manager=resumable_source_manager,
                api_version=STRIPE_API_VERSION_ACACIA,
            ):
                rows.extend(table.to_pylist())

        assert [row["id"] for row in rows] == ["pm_cus_1"]
        row = rows[0]
        assert row["customer"] == "cus_1"
        if expect_stamped:
            assert row[HISTORY_EVENT_ID_COLUMN] == f"{HISTORY_SNAPSHOT_EVENT_TYPE}:pm_cus_1:cus_1"
            assert row[HISTORY_EVENT_TYPE_COLUMN] == HISTORY_SNAPSHOT_EVENT_TYPE
            assert isinstance(row[HISTORY_CAPTURED_AT_COLUMN], int)
        else:
            assert HISTORY_EVENT_ID_COLUMN not in row


class TestWebhookUpsertCollapse:
    @parameterized.expand(
        [
            # One Stripe operation stamps every event it emits with the same whole second, so a
            # payment's invoice.updated and invoice.paid tie on `created`. The batch holds the
            # rows in arrival order, so the last row carries the newer state. Keeping the first
            # row left the invoice at `open` in the warehouse while Stripe showed `paid`, and
            # the sync still reported success.
            ("tie broken by arrival order", [(1700000100, "open"), (1700000100, "paid")], "paid"),
            # A redelivery can arrive after a newer event, so a plain last-row-wins rule would
            # reinstate the older state.
            ("older event delivered last", [(1700000100, "paid"), (1700000050, "open")], "paid"),
            # Stripe does not deliver events in order and the webhook handler does not finish them
            # in order, so on a `created` tie the stale snapshot can be the last row.
            ("tie with the stale snapshot last", [(1700000100, "paid"), (1700000100, "open")], "paid"),
            ("tie between draft and open", [(1700000100, "open"), (1700000100, "draft")], "open"),
            # An uncollectible invoice can still be paid or voided.
            ("tie after uncollectible", [(1700000100, "void"), (1700000100, "uncollectible")], "void"),
        ]
    )
    def test_latest_state_per_object_wins(
        self, _name: str, deliveries: list[tuple[int, str]], expected_status: str
    ) -> None:
        events = table_from_py_list(
            [
                _event_row(
                    f"evt_{index}",
                    "invoice.updated",
                    event_created,
                    {"id": "in_1", "object": "invoice", "created": 1700000000, "status": status},
                )
                for index, (event_created, status) in enumerate(deliveries)
            ]
        )
        rows = stripe_module._webhook_table_transformer(events).to_pylist()
        assert [row["status"] for row in rows] == [expected_status]


class TestWebhookEventRows:
    _FILES = [
        [_event_row("evt_paid", "invoice.paid", 1700000100, {"id": "in_1", "object": "invoice", "status": "paid"})],
        [
            _event_row(
                "evt_open", "invoice.finalized", 1700000100, {"id": "in_1", "object": "invoice", "status": "open"}
            ),
            _event_row("evt_paid", "invoice.paid", 1700000100, {"id": "in_1", "object": "invoice", "status": "paid"}),
        ],
    ]

    def _rows(self, *, webhook_history: bool) -> pa.Table:
        config = StripeSourceConfig(
            auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test")
        )
        result = SourceDriver(StripeSource(), config, webhook_files=self._FILES).run(
            INVOICE_RESOURCE_NAME, [], webhook_history=webhook_history
        )
        assert result.raised is None
        return pa.concat_tables(result.items)

    def test_history_read_keeps_every_event_once(self) -> None:
        rows = self._rows(webhook_history=True)

        assert [
            (row[EVENT_ID_COLUMN], row["status"], row[EVENT_TIME_COLUMN], row[EVENT_RANK_COLUMN])
            for row in rows.to_pylist()
        ] == [
            ("evt_open", "open", datetime.fromtimestamp(1700000100, UTC), 2),
            ("evt_paid", "paid", datetime.fromtimestamp(1700000100, UTC), 4),
        ]
        assert latest_event_per_key(rows, ["id"]).column("status").to_pylist() == ["paid"]

    def test_history_read_reads_a_truncated_invoice_once_for_all_its_events(self) -> None:
        files = [
            [
                _event_row("evt_open", "invoice.finalized", 1700000100, {**_INCOMPLETE_INVOICE, "status": "open"}),
                _event_row("evt_paid", "invoice.paid", 1700000200, _INCOMPLETE_INVOICE),
            ]
        ]
        config = StripeSourceConfig(
            auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test")
        )

        result = SourceDriver(StripeSource(), config, webhook_files=files).run(
            INVOICE_RESOURCE_NAME,
            lambda request: ScriptedResponse(json=_stripe_list(_ALL_LINES, request.path)),
            webhook_history=True,
        )

        assert result.raised is None
        assert result.paths == ["/v1/invoices/in_1/lines"]
        assert [
            (row[EVENT_ID_COLUMN], row[EVENT_TIME_COLUMN], row["status"], len(orjson.loads(row["lines"])["data"]))
            for row in pa.concat_tables(result.items).to_pylist()
        ] == [
            ("evt_open", datetime.fromtimestamp(1700000100, UTC), "open", len(_ALL_LINES)),
            ("evt_paid", datetime.fromtimestamp(1700000200, UTC), "paid", len(_ALL_LINES)),
        ]

    def test_read_without_history_keeps_the_latest_object_only(self) -> None:
        rows = self._rows(webhook_history=False)

        assert rows.column("status").to_pylist() == ["paid"]
        assert not set(WEBHOOK_EVENT_COLUMNS) & set(rows.column_names)


def _stripe_list(data: list[dict[str, Any]], url: str, has_more: bool = False) -> dict[str, Any]:
    return {"object": "list", "data": data, "has_more": has_more, "url": url}


_FIRST_PAGE = [{"id": f"line_{i}"} for i in range(10)]
_ALL_LINES = [*_FIRST_PAGE, {"id": "line_10"}]


def _error(status: int, error_type: str, code: str) -> ScriptedResponse:
    return ScriptedResponse(status=status, json={"error": {"type": error_type, "code": code, "message": "Rejected"}})


_INCOMPLETE_INVOICE = {
    "id": "in_1",
    "object": "invoice",
    "status": "paid",
    "lines": _stripe_list(_FIRST_PAGE, "/v1/invoices/in_1/lines", True),
}


def _subscription_is(
    *, status: str, discounts: list[Any], items: list[dict[str, Any]]
) -> Callable[[dict[str, Any]], bool]:
    def check(row: dict[str, Any]) -> bool:
        assert row["status"] == status
        assert orjson.loads(row["discounts"]) == discounts
        assert orjson.loads(row["items"])["data"] == items
        return True

    return check


class TestWebhookRefetch:
    def _transform_events(self, endpoint: str, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        refetcher = WebhookObjectRefetcher(
            stripe_module.WEBHOOK_REFETCH[endpoint],
            MagicMock(),
            client_factory_provider=lambda: stripe_module._refetch_client_factory(
                "sk_test", None, STRIPE_API_VERSION_ACACIA
            ),
        )
        return stripe_module._refetching_webhook_table_transformer(refetcher)(table_from_py_list(events)).to_pylist()

    def _transform(self, endpoint: str, obj: dict[str, Any]) -> list[dict[str, Any]]:
        return self._transform_events(endpoint, [_event_row("evt_1", f"{obj['object']}.updated", 1700000100, obj)])

    @parameterized.expand(
        [
            (
                "conflicting snapshots",
                [
                    (1700000100, {"balance": 50, "email": "metadata@example.com"}),
                    (1700000100, {"balance": 0, "email": "balance@example.com"}),
                    (1700000100, {"balance": 50, "email": "tax@example.com"}),
                ],
                0,
                "current@example.com",
                1,
            ),
            (
                "identical retries",
                [(1700000100, {"balance": 50}), (1700000100, {"balance": 50})],
                50,
                None,
                0,
            ),
            (
                "different seconds",
                [(1700000100, {"balance": 0}), (1700000200, {"balance": 50})],
                50,
                None,
                0,
            ),
            (
                "newer rank clears an older conflict",
                [
                    (1700000100, {"balance": 0}),
                    (1700000100, {"balance": 50}),
                    (1700000200, {"balance": 25}),
                ],
                25,
                None,
                0,
            ),
        ]
    )
    def test_customer_ties_read_only_when_winning_snapshots_conflict(
        self,
        _name: str,
        deliveries: list[tuple[int, dict[str, Any]]],
        expected_balance: int,
        expected_email: str | None,
        expected_requests: int,
    ) -> None:
        events = [
            _event_row(f"evt_{index}", "customer.updated", created, {"id": "cus_1", "object": "customer", **fields})
            for index, (created, fields) in enumerate(deliveries)
        ]
        current = {"id": "cus_1", "object": "customer", "balance": 0, "email": "current@example.com"}

        with scripted_network([ScriptedResponse(json=current)]) as network:
            rows = self._transform_events(CUSTOMER_RESOURCE_NAME, events)

        assert [request.path for request in network.requests_log] == ["/v1/customers/cus_1"] * expected_requests
        assert len(rows) == 1
        assert rows[0]["balance"] == expected_balance
        if expected_email is not None:
            assert rows[0]["email"] == expected_email

    def test_invoice_status_rank_breaks_tie_without_a_read(self) -> None:
        events = [
            _event_row("evt_paid", "invoice.paid", 1700000100, {"id": "in_1", "object": "invoice", "status": "paid"}),
            _event_row(
                "evt_open", "invoice.updated", 1700000100, {"id": "in_1", "object": "invoice", "status": "open"}
            ),
        ]

        with scripted_network([]) as network:
            rows = self._transform_events(INVOICE_RESOURCE_NAME, events)

        assert network.requests_log == []
        assert [row["status"] for row in rows] == ["paid"]

    @parameterized.expand(
        [
            ("rejected", _error(400, "invalid_request_error", "parameter_unknown")),
            ("deleted", ScriptedResponse(json={"id": "cus_1", "object": "customer", "deleted": True})),
        ]
    )
    def test_unusable_customer_read_keeps_row_order_winner(self, _name: str, answer: ScriptedResponse) -> None:
        events = [
            _event_row("evt_1", "customer.updated", 1700000100, {"id": "cus_1", "object": "customer", "balance": 0}),
            _event_row("evt_2", "customer.updated", 1700000100, {"id": "cus_1", "object": "customer", "balance": 50}),
        ]

        with scripted_network([answer]) as network:
            rows = self._transform_events(CUSTOMER_RESOURCE_NAME, events)

        assert [request.path for request in network.requests_log] == ["/v1/customers/cus_1"]
        assert [row["balance"] for row in rows] == [50]

    def test_two_conflicted_customers_are_read_once_each_in_object_order(self) -> None:
        events = [
            _event_row("evt_1", "customer.updated", 1700000100, {"id": "cus_1", "object": "customer", "balance": 50}),
            _event_row("evt_2", "customer.updated", 1700000100, {"id": "cus_2", "object": "customer", "balance": 50}),
            _event_row("evt_3", "customer.updated", 1700000100, {"id": "cus_1", "object": "customer", "balance": 25}),
            _event_row("evt_4", "customer.updated", 1700000100, {"id": "cus_2", "object": "customer", "balance": 25}),
        ]

        def script(request: RecordedRequest) -> ScriptedResponse:
            customer_id = request.path.rsplit("/", 1)[-1]
            return ScriptedResponse(json={"id": customer_id, "object": "customer", "balance": 0})

        with scripted_network(script) as network:
            rows = self._transform_events(CUSTOMER_RESOURCE_NAME, events)

        assert sorted(request.path for request in network.requests_log) == [
            "/v1/customers/cus_1",
            "/v1/customers/cus_2",
        ]
        assert [(row["id"], row["balance"]) for row in rows] == [("cus_1", 0), ("cus_2", 0)]

    @parameterized.expand(
        [
            (
                "invoice lines past the first page",
                INVOICE_RESOURCE_NAME,
                _INCOMPLETE_INVOICE,
                {"/v1/invoices/in_1/lines": ({"limit": "100"}, _stripe_list(_ALL_LINES, "/v1/invoices/in_1/lines"))},
                lambda row: (
                    row["status"] == "paid"
                    and [line["id"] for line in orjson.loads(row["lines"])["data"]]
                    == [expected["id"] for expected in _ALL_LINES]
                ),
            ),
            (
                "credit note lines past the first page",
                CREDIT_NOTE_RESOURCE_NAME,
                {
                    "id": "cn_1",
                    "object": "credit_note",
                    "lines": _stripe_list(_FIRST_PAGE, "/v1/credit_notes/cn_1/lines", True),
                },
                {
                    "/v1/credit_notes/cn_1/lines": (
                        {"limit": "100"},
                        _stripe_list(_ALL_LINES, "/v1/credit_notes/cn_1/lines"),
                    )
                },
                lambda row: len(orjson.loads(row["lines"])["data"]) == len(_ALL_LINES),
            ),
            (
                "tiers of a price archived since the event",
                PRICE_RESOURCE_NAME,
                {"id": "price_1", "object": "price", "billing_scheme": "tiered", "active": True},
                {
                    "/v1/prices/price_1": (
                        {"expand[0]": "tiers"},
                        {
                            "id": "price_1",
                            "object": "price",
                            "billing_scheme": "tiered",
                            "active": False,
                            "tiers": [{"up_to": 10, "unit_amount": 5}, {"up_to": None, "unit_amount": 3}],
                        },
                    )
                },
                lambda row: row["active"] is True and len(orjson.loads(row["tiers"])) == 2,
            ),
            (
                "discounts of a subscription changed since the event",
                SUBSCRIPTION_RESOURCE_NAME,
                {
                    "id": "sub_1",
                    "object": "subscription",
                    "status": "active",
                    "discounts": ["di_1", "di_removed"],
                    "items": {
                        "object": "list",
                        "data": [{"id": "si_1", "discounts": ["di_2"]}, {"id": "si_2", "discounts": []}],
                    },
                },
                {
                    "/v1/subscriptions/sub_1": (
                        {"expand[0]": "discounts", "expand[1]": "items.data.discounts"},
                        {
                            "id": "sub_1",
                            "object": "subscription",
                            "status": "canceled",
                            "discounts": [
                                {"id": "di_1", "object": "discount", "coupon": {"id": "co_1"}},
                                {"id": "di_added", "object": "discount", "coupon": {"id": "co_3"}},
                            ],
                            "items": {
                                "object": "list",
                                "data": [
                                    {
                                        "id": "si_1",
                                        "discounts": [{"id": "di_2", "object": "discount", "coupon": {"id": "co_2"}}],
                                    },
                                    {"id": "si_2", "discounts": []},
                                ],
                            },
                        },
                    )
                },
                _subscription_is(
                    status="active",
                    discounts=[{"id": "di_1", "object": "discount", "coupon": {"id": "co_1"}}, "di_removed"],
                    items=[
                        {"id": "si_1", "discounts": [{"id": "di_2", "object": "discount", "coupon": {"id": "co_2"}}]},
                        {"id": "si_2", "discounts": []},
                    ],
                ),
            ),
        ]
    )
    def test_incomplete_object_is_completed(
        self,
        _name: str,
        endpoint: str,
        event_object: dict[str, Any],
        answers: dict[str, tuple[dict[str, str], dict[str, Any]]],
        row_is_complete: Callable[[dict[str, Any]], bool],
    ) -> None:
        def script(request: RecordedRequest) -> ScriptedResponse:
            return ScriptedResponse(json=answers[request.path][1])

        with scripted_network(script) as network:
            rows = self._transform(endpoint, event_object)

        sent = [
            (request.path, {name: request.param(name) for name in answers[request.path][0]})
            for request in network.requests_log
        ]
        assert sent == [(path, params) for path, (params, _) in answers.items()]
        assert len(rows) == 1
        assert row_is_complete(rows[0])

    @parameterized.expand(
        [
            (
                "complete object",
                {"lines": _stripe_list(_FIRST_PAGE, "/v1/invoices/in_1/lines")},
                _error(404, "invalid_request_error", "resource_missing"),
                0,
            ),
            ("object deleted since the event", {}, _error(404, "invalid_request_error", "resource_missing"), 1),
            ("object Stripe rejects", {}, _error(400, "invalid_request_error", "parameter_unknown"), 1),
        ]
    )
    def test_event_payload_is_kept(
        self, _name: str, fields: dict[str, Any], answer: ScriptedResponse, expected_requests: int
    ) -> None:
        with scripted_network([answer]) as network:
            rows = self._transform(INVOICE_RESOURCE_NAME, {**_INCOMPLETE_INVOICE, **fields})

        assert len(network.requests_log) == expected_requests
        assert [line["id"] for line in orjson.loads(rows[0]["lines"])["data"]] == [
            expected["id"] for expected in _FIRST_PAGE
        ]

    @parameterized.expand(
        [
            ("revoked key", _error(401, "invalid_request_error", "api_key_expired"), stripe_lib.AuthenticationError),
            (
                "missing permission",
                _error(403, "invalid_request_error", "secret_key_required"),
                stripe_lib.PermissionError,
            ),
        ]
    )
    def test_account_wide_error_fails_the_batch(
        self, _name: str, answer: ScriptedResponse, error: type[Exception]
    ) -> None:
        with scripted_network([answer]), pytest.raises(error):
            self._transform(INVOICE_RESOURCE_NAME, _INCOMPLETE_INVOICE)

    def test_events_of_one_object_share_one_read(self) -> None:
        refetcher = WebhookObjectRefetcher(
            stripe_module.WEBHOOK_REFETCH[INVOICE_RESOURCE_NAME],
            MagicMock(),
            client_factory_provider=lambda: stripe_module._refetch_client_factory(
                "sk_test", None, STRIPE_API_VERSION_ACACIA
            ),
        )

        with scripted_network(lambda request: ScriptedResponse(json=_stripe_list(_ALL_LINES, request.path))) as network:
            rows = refetcher.complete([{**_INCOMPLETE_INVOICE, "status": "open"}, _INCOMPLETE_INVOICE])

        assert len(network.requests_log) == 1
        assert [(row["status"], len(row["lines"]["data"])) for row in rows] == [
            ("open", len(_ALL_LINES)),
            ("paid", len(_ALL_LINES)),
        ]

    def test_webhook_sync_completes_invoice_lines(self) -> None:
        source = StripeSource()
        config = StripeSourceConfig(
            auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test")
        )
        webhooks = MagicMock(spec=WebhookSourceManager)
        webhooks.webhook_enabled = mock.AsyncMock(return_value=True)
        events = table_from_py_list([_event_row("evt_1", "invoice.paid", 1700000100, _INCOMPLETE_INVOICE)])

        with scripted_network(lambda request: ScriptedResponse(json=_stripe_list(_ALL_LINES, request.path))):
            inputs = source_inputs(INVOICE_RESOURCE_NAME)
            with mock.patch.object(source, "get_webhook_source_manager", return_value=webhooks):
                response = source.source_for_pipeline(config, source.get_resumable_source_manager(inputs), inputs)
            response.items()
            transformer = webhooks.get_items.call_args.kwargs["table_transformer"]
            rows = transformer(events).to_pylist()

        assert len(orjson.loads(rows[0]["lines"])["data"]) == len(_ALL_LINES)
        assert webhooks.get_items.call_args.kwargs["batch_row_limit"] == stripe_module.STRIPE_CHUNK_SIZE

    def test_client_takes_a_pacer_turn_before_every_line_page(self) -> None:
        turns: list[str] = []
        pages = [
            ScriptedResponse(json=_stripe_list(_FIRST_PAGE, "/v1/invoices/in_1/lines", has_more=True)),
            ScriptedResponse(json=_stripe_list([{"id": "line_10"}], "/v1/invoices/in_1/lines")),
        ]
        client = stripe_module._refetch_client_factory("sk_test", None, STRIPE_API_VERSION_ACACIA)(
            lambda _retry_after: None, lambda: turns.append("turn")
        )

        with scripted_network(pages):
            lines = list(client.invoices.line_items.list("in_1", params={"limit": 10}).auto_paging_iter())

        assert len(lines) == 11
        assert turns == ["turn", "turn"]


class TestEndpointCatalogWiring:
    def setup_method(self):
        self.resources = stripe_module._build_resources(MagicMock(), logger=None)

    @pytest.mark.parametrize("endpoint", [e for e in ENDPOINTS if e not in WEBHOOK_ONLY_ENDPOINTS])
    def test_every_pollable_endpoint_has_a_resource(self, endpoint):
        # get_rows raises "Stripe endpoint does not exist" for anything listed in ENDPOINTS but not
        # wired into _build_resources, failing the sync for that table only once a user enables it.
        assert endpoint in self.resources

    def test_nested_resources_declare_a_registered_parent(self):
        # _resolve_to_flat looks the parent up in the same map to pick the endpoint it probes for
        # permissions, so an unregistered parent name KeyErrors during credential validation.
        for name, resource in self.resources.items():
            if isinstance(resource, StripeNestedResource):
                assert resource.parent_name in self.resources, name


class TestPartitioningAndColumnHints:
    def _source(self, endpoint: str) -> Any:
        manager = MagicMock(spec=WebhookSourceManager)
        manager.webhook_enabled = mock.AsyncMock(return_value=False)
        return stripe_module.stripe_source(
            api_key="sk_test_123",
            account_id=None,
            endpoint=endpoint,
            db_incremental_field_last_value=None,
            db_incremental_field_earliest_value=None,
            logger=MagicMock(adebug=mock.AsyncMock()),
            resumable_source_manager=MagicMock(can_resume=MagicMock(return_value=False)),
            webhook_source_manager=manager,
            api_version=STRIPE_API_VERSION_ACACIA,
        )

    @pytest.mark.parametrize("endpoint", NON_PARTITIONED_ENDPOINTS)
    def test_timestampless_endpoints_are_not_partitioned(self, endpoint):
        # These Stripe objects carry no timestamp at all. Partitioning them would fall back to
        # "created" and the datetime partitioner KeyErrors on the first row, killing the sync.
        response = self._source(endpoint)
        assert response.partition_keys is None
        assert response.partition_mode is None
        assert response.partition_count is None

    @pytest.mark.parametrize(
        "endpoint,expected_key",
        [
            (PAYMENT_INTENT_RESOURCE_NAME, "created"),
            (SUBSCRIPTION_ITEM_RESOURCE_NAME, "created"),
            (CUSTOMER_RESOURCE_NAME, "created"),
        ],
    )
    def test_timestamped_endpoints_keep_weekly_partitioning(self, endpoint, expected_key):
        response = self._source(endpoint)
        assert response.partition_keys == [expected_key]
        assert response.partition_mode == "datetime"
        assert response.partition_format == "week"

    def test_endpoint_without_managed_schema_gets_no_column_hints(self):
        # Only the original Stripe tables have a canonical schema in external_table_definitions.
        # Looking one up for a table that has none used to KeyError before the source ran a row.
        assert self._source(PAYMENT_INTENT_RESOURCE_NAME).column_hints == {}

    def test_endpoint_with_managed_schema_keeps_its_column_hints(self):
        column_hints = self._source(CHARGE_RESOURCE_NAME).column_hints
        assert column_hints
        assert column_hints["amount"] is not None

    def test_credit_balance_summary_keys_on_the_credit_grant(self):
        # The summary is a per-customer view rather than a stored object, so it has no `id`. Keying
        # it on "id" would merge every row onto a null key and collapse the table to one row.
        assert self._source(BILLING_CREDIT_BALANCE_SUMMARY_RESOURCE_NAME).primary_keys == ["credit_grant"]

    def test_other_endpoints_keep_the_id_primary_key(self):
        assert self._source(CHARGE_RESOURCE_NAME).primary_keys == ["id"]


class TestCreditBalanceSummaryFanout:
    def _run(self, grants: list[dict[str, Any]]) -> tuple[list[dict], list[dict]]:
        retrieved: list[dict] = []

        def retrieve(params):
            retrieved.append(params)
            return {"object": "billing.credit_balance_summary", "customer": params["customer"], "balances": []}

        client = MagicMock()
        client.billing.credit_balance_summary.retrieve.side_effect = retrieve
        client.billing.credit_grants.list.return_value = _list_object(grants)

        resource = stripe_module._build_resources(client, logger=None)[BILLING_CREDIT_BALANCE_SUMMARY_RESOURCE_NAME]
        resumable_source_manager = MagicMock()
        resumable_source_manager.can_resume.return_value = False

        with (
            patch.object(stripe_module, "StripeClient"),
            patch.object(
                stripe_module,
                "_build_resources",
                return_value={BILLING_CREDIT_BALANCE_SUMMARY_RESOURCE_NAME: resource},
            ),
        ):
            rows: list[dict] = []
            for table in get_rows(
                api_key="sk_test_123",
                endpoint=BILLING_CREDIT_BALANCE_SUMMARY_RESOURCE_NAME,
                account_id=None,
                db_incremental_field_last_value=None,
                db_incremental_field_earliest_value=None,
                logger=MagicMock(),
                resumable_source_manager=resumable_source_manager,
                api_version=STRIPE_API_VERSION_ACACIA,
            ):
                rows.extend(table.to_pylist())
        return rows, retrieved

    def test_scopes_each_retrieve_to_its_grant_and_customer(self):
        # The retrieve needs the grant's customer as well as its id, so the fan-out has to read a
        # field off the parent object — passing the parent id alone would 400 on the missing filter.
        rows, retrieved = self._run([{"id": "credgr_1", "customer": "cus_1"}])

        assert retrieved == [
            {"customer": "cus_1", "filter": {"type": "credit_grant", "credit_grant": "credgr_1"}},
        ]
        assert [row["credit_grant"] for row in rows] == ["credgr_1"]
        assert [row["customer"] for row in rows] == ["cus_1"]

    def test_skips_grants_issued_to_an_account(self):
        # Grants made to an Account carry `customer_account` instead of `customer`; scoping the
        # summary on a missing customer would make Stripe reject the request.
        rows, retrieved = self._run(
            [
                {"id": "credgr_acct", "customer": None, "customer_account": "acct_1"},
                {"id": "credgr_cus", "customer": "cus_1"},
            ]
        )

        assert [params["filter"]["credit_grant"] for params in retrieved] == ["credgr_cus"]
        assert [row["credit_grant"] for row in rows] == ["credgr_cus"]


class TestCreditBalanceTransactionFanout:
    def _run(self, grants: list[dict[str, Any]]) -> tuple[list[dict], list[dict]]:
        listed: list[dict] = []

        def list_transactions(params):
            listed.append(params)
            return _list_object([{"id": f"cbtxn_{params['credit_grant']}", "credit_grant": params["credit_grant"]}])

        client = MagicMock()
        client.billing.credit_balance_transactions.list.side_effect = list_transactions
        client.billing.credit_grants.list.return_value = _list_object(grants)

        resource = stripe_module._build_resources(client, logger=None)[BILLING_CREDIT_BALANCE_TRANSACTION_RESOURCE_NAME]
        resumable_source_manager = MagicMock()
        resumable_source_manager.can_resume.return_value = False

        with (
            patch.object(stripe_module, "StripeClient"),
            patch.object(
                stripe_module,
                "_build_resources",
                return_value={BILLING_CREDIT_BALANCE_TRANSACTION_RESOURCE_NAME: resource},
            ),
        ):
            rows: list[dict] = []
            for table in get_rows(
                api_key="sk_test_123",
                endpoint=BILLING_CREDIT_BALANCE_TRANSACTION_RESOURCE_NAME,
                account_id=None,
                db_incremental_field_last_value=None,
                db_incremental_field_earliest_value=None,
                logger=MagicMock(),
                resumable_source_manager=resumable_source_manager,
                api_version=STRIPE_API_VERSION_ACACIA,
            ):
                rows.extend(table.to_pylist())
        return rows, listed

    def test_scopes_each_list_call_to_its_grant_and_customer(self):
        # Stripe rejects `/v1/billing/credit_balance_transactions` outright without a `customer`
        # filter ("Must provide customer or customer_account") — calling it as an unscoped list, the
        # way every other top-level resource is called, 400s on every single sync.
        rows, listed = self._run([{"id": "credgr_1", "customer": "cus_1"}])

        assert listed == [{"customer": "cus_1", "limit": DEFAULT_LIMIT, "credit_grant": "credgr_1"}]
        assert [row["credit_grant"] for row in rows] == ["credgr_1"]

    def test_skips_grants_issued_to_an_account(self):
        # Grants made to an Account carry `customer_account` instead of `customer`; scoping the
        # request on a missing customer would make Stripe reject it the same way.
        rows, listed = self._run(
            [
                {"id": "credgr_acct", "customer": None, "customer_account": "acct_1"},
                {"id": "credgr_cus", "customer": "cus_1"},
            ]
        )

        assert [params["credit_grant"] for params in listed] == ["credgr_cus"]
        assert [row["credit_grant"] for row in rows] == ["credgr_cus"]


class TestSchemaWebhookCapability:
    def setup_method(self):
        self.source = StripeSource()
        config = StripeSourceConfig(
            auth_method=StripeAuthMethodConfig(selection="api_key", stripe_secret_key="sk_test_123")
        )
        self.by_name = {s.name: s for s in self.source.get_schemas(config, team_id=1)}

    def test_webhook_capability_matches_event_map(self):
        # supports_webhooks must track the webhook-event map exactly (plus webhook-only tables),
        # so the capability and the actual event subscription never drift apart.
        for name, schema in self.by_name.items():
            expected = name in RESOURCE_TO_STRIPE_WEBHOOK_EVENT or schema.webhook_only
            assert schema.supports_webhooks is expected, name

    def test_balance_transaction_does_not_offer_webhook_sync(self):
        assert self.by_name[BALANCE_TRANSACTION_RESOURCE_NAME].supports_webhooks is False


class TestCreateWebhookPermissionErrorCopy:
    # Regression test: a permission-denied webhook creation used to always tell the user to add
    # the "Write" permission to their API key, even when the source was connected via OAuth and
    # has no API key to edit. Stripe's connected-account refusal also reads as a permission error,
    # but neither a wider scope nor a reconnect can lift it, and Stripe never grants an app webhook
    # write, so `unreachable_phrase` guards against advice the user cannot act on.
    @parameterized.expand(
        [
            (
                "api_key",
                "forbidden",
                "Give it Write access on Webhook endpoints in Stripe, then select Try again",
                None,
            ),
            ("oauth", "forbidden", "cannot create webhooks", "reconnect"),
            (
                "oauth",
                "You do not have permission to configure webhook endpoints on connected accounts.",
                "on your platform account in Stripe",
                "reconnect",
            ),
        ]
    )
    def test_permission_error_message_matches_auth_method(
        self, auth_method, stripe_message, expected_phrase, unreachable_phrase
    ):
        with patch.object(stripe_module, "StripeClient") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.webhook_endpoints.create.side_effect = stripe_lib.PermissionError(stripe_message)

            result = create_webhook(
                api_key="sk_test_123",
                stripe_account_id=None,
                webhook_url="https://example.com/webhook",
                api_version=STRIPE_API_VERSION_ACACIA,
                auth_method=auth_method,
            )

        assert result.success is False
        assert expected_phrase in (result.error or "")
        if unreachable_phrase:
            assert unreachable_phrase not in (result.error or "")


class TestCreateWebhookFailureCopy:
    # Regression test: these failures used to surface Stripe's raw error verbatim, so the user
    # couldn't tell the cause or how to recover.
    @parameterized.expand(
        [
            (
                "webhook_limit",
                stripe_lib.InvalidRequestError(
                    "You have reached the maximum of 100 test webhook endpoints.", param=None
                ),
                "webhook endpoint limit",
            ),
            (
                "network_error",
                stripe_lib.APIConnectionError(
                    "Unexpected error communicating with Stripe. If this problem persists, let us know at "
                    "support@stripe.com.\n\n(Network error: ConnectionError: connection refused)"
                ),
                "couldn't reach Stripe",
            ),
        ]
    )
    def test_failure_gives_actionable_message(self, _name, error, expected_phrase):
        with patch.object(stripe_module, "StripeClient") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.webhook_endpoints.create.side_effect = error

            result = create_webhook(
                api_key="sk_test_123",
                stripe_account_id=None,
                webhook_url="https://example.com/webhook",
                api_version=STRIPE_API_VERSION_ACACIA,
            )

        assert result.success is False
        assert expected_phrase in (result.error or "")
        assert "manually" in (result.error or "")
        assert "support@stripe.com" not in (result.error or "")


class TestRepinWebhookApiVersion:
    _URL = "https://example.com/webhook"

    def _endpoint(self, api_version: str | None) -> SimpleNamespace:
        return SimpleNamespace(
            id="we_old",
            url=self._URL,
            api_version=api_version,
            enabled_events=["invoice.paid", "customer.created"],
            description="PostHog data warehouse webhook",
        )

    def _client(self, mock_client_cls: MagicMock, endpoint: SimpleNamespace) -> MagicMock:
        client = mock_client_cls.return_value
        client.webhook_endpoints.list.return_value = _list_object([endpoint])
        client.webhook_endpoints.create.return_value = SimpleNamespace(id="we_new", secret="whsec_new")
        return client

    @parameterized.expand(
        [
            ("subscription is copied", ["invoice.paid", "customer.created"], ["invoice.paid", "customer.created"]),
            # An endpoint with nothing enabled must not come back subscribed to every Stripe event.
            ("nothing enabled stays empty", [], []),
        ]
    )
    def test_replacement_is_pinned_and_keeps_the_old_endpoint(
        self, _name: str, enabled_events: list[str], expected_events: list[str]
    ):
        # Stripe takes api_version on create only, so the endpoint has to be replaced. The old
        # endpoint must survive this call: its deliveries are the only ones that verify until the
        # caller stores the new signing secret.
        with patch.object(stripe_module, "StripeClient") as mock_client_cls:
            endpoint = self._endpoint(None)
            endpoint.enabled_events = enabled_events
            client = self._client(mock_client_cls, endpoint)

            repin = stripe_module.create_pinned_webhook_replacement(
                api_key="sk_test_123",
                stripe_account_id=None,
                webhook_url=self._URL,
                api_version=STRIPE_API_VERSION_ACACIA,
            )

        params = client.webhook_endpoints.create.call_args.kwargs["params"]
        assert params["api_version"] == STRIPE_API_VERSION_ACACIA
        assert params["url"] == self._URL
        assert params["enabled_events"] == expected_events
        client.webhook_endpoints.delete.assert_not_called()

        assert repin.status == "replaced"
        assert repin.signing_secret == "whsec_new"
        assert repin.replaced_endpoint_id == "we_old"

    @parameterized.expand(
        [
            # A second run must not rotate the signing secret of an endpoint that is already on
            # the version, and a source whose endpoint was removed in Stripe has nothing to repin.
            ("already pinned", STRIPE_API_VERSION_ACACIA, "https://example.com/webhook", "already_pinned"),
            ("no endpoint on this url", None, "https://example.com/other", "no_endpoint"),
        ]
    )
    def test_no_replacement_without_drift(self, _name: str, api_version: str | None, url: str, expected: str):
        with patch.object(stripe_module, "StripeClient") as mock_client_cls:
            endpoint = self._endpoint(api_version)
            endpoint.url = url
            client = self._client(mock_client_cls, endpoint)

            repin = stripe_module.create_pinned_webhook_replacement(
                api_key="sk_test_123",
                stripe_account_id=None,
                webhook_url=self._URL,
                api_version=STRIPE_API_VERSION_ACACIA,
            )

        assert repin.status == expected
        client.webhook_endpoints.create.assert_not_called()

    def test_a_replacement_without_a_secret_is_a_failure_that_names_the_endpoint(self):
        # Stripe returns the signing secret once, at create. A replacement whose secret never
        # arrived can never verify a delivery, and reporting it as replaced would delete the
        # working endpoint and leave only the unusable one.
        with patch.object(stripe_module, "StripeClient") as mock_client_cls:
            client = self._client(mock_client_cls, self._endpoint(None))
            client.webhook_endpoints.create.return_value = SimpleNamespace(id="we_new", secret=None)

            repin = stripe_module.create_pinned_webhook_replacement(
                api_key="sk_test_123",
                stripe_account_id=None,
                webhook_url=self._URL,
                api_version=STRIPE_API_VERSION_ACACIA,
            )

        assert repin.status == "failed"
        assert repin.created_endpoint_id == "we_new"
        client.webhook_endpoints.delete.assert_not_called()


class TestStripeAppManifestCoversSourcePermissions:
    # Regression test: PERMISSIONS drives the pre-filled restricted-key form, while the Stripe app
    # manifest drives what an OAuth connection is granted. The two drifted twice (rak_webhook_write
    # in April, rak_coupon_read in July), each time leaving OAuth users unable to create a webhook
    # or import coupons while the key path worked. The manifest is the checked-in source of truth
    # for the OAuth grant, so it must cover every scope the source asks a key for.
    # Stripe rejects an app manifest that requests these, with "requesting <name> permission is
    # disallowed", so the app can never hold them however much the source wants them. A restricted
    # key still can, and the key-creation form still asks for them. Listing one here says the OAuth
    # path goes without it, not that the source stopped needing it.
    MANIFEST_DISALLOWED = {"webhook_write"}

    def test_every_source_permission_is_requested_by_the_app(self):
        manifest_path = Path(settings.BASE_DIR) / "services" / "stripe-app" / "stripe-app.json"
        granted = {entry["permission"] for entry in orjson.loads(manifest_path.read_bytes())["permissions"]}

        # A restricted-key scope is the app permission name with a `rak_` prefix.
        required = {permission.removeprefix("rak_") for permission in PERMISSIONS} - self.MANIFEST_DISALLOWED

        assert required, "PERMISSIONS is empty, so this assertion would pass vacuously"
        assert required - granted == set()

    def test_every_app_read_permission_is_asked_of_a_restricted_key(self):
        # The reverse drift: a table's scope reached the OAuth grant but not the key form (Event and
        # twelve other read scopes), so key users got a 403 the moment they enabled the table.
        manifest_path = Path(settings.BASE_DIR) / "services" / "stripe-app" / "stripe-app.json"
        granted = {entry["permission"] for entry in orjson.loads(manifest_path.read_bytes())["permissions"]}
        key_scopes = {permission.removeprefix("rak_") for permission in PERMISSIONS}

        # A write scope on a restricted key includes the matching read scope.
        missing = {
            permission
            for permission in granted
            if permission.endswith("_read")
            and permission not in key_scopes
            and permission.replace("_read", "_write") not in key_scopes
        }

        assert missing == set()

    def test_manifest_omits_every_disallowed_permission(self):
        manifest_path = Path(settings.BASE_DIR) / "services" / "stripe-app" / "stripe-app.json"
        granted = {entry["permission"] for entry in orjson.loads(manifest_path.read_bytes())["permissions"]}

        assert granted & self.MANIFEST_DISALLOWED == set()


class TestStripeWarehouseParentFanout:
    """The `CustomerBalanceTransaction` sweep reading its parent from the warehouse."""

    @parameterized.expand(
        [
            (CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME, [CUSTOMER_RESOURCE_NAME]),
            (CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME, []),
            (CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME, []),
            (ENTITLEMENTS_ACTIVE_ENTITLEMENT_RESOURCE_NAME, []),
            (BILLING_CREDIT_BALANCE_SUMMARY_RESOURCE_NAME, []),
            (CUSTOMER_RESOURCE_NAME, []),
        ]
    )
    def test_only_the_converted_child_declares_a_warehouse_parent(self, schema_name, expected):
        # The checked statement of which children opted in — the blast radius a reviewer reads.
        assert StripeSource().get_required_parent_schemas(schema_name) == expected

    def test_the_sweep_never_pages_the_customer_listing(self, tmp_path):
        # The silent-no-op guard. Declaring a parent without threading the flag and source id
        # leaves the sweep on the API path while the fan-out telemetry reports "warehouse", so
        # the test asserts the listing method is not merely unnecessary but never called.
        uri = _write_customer_parent_table(tmp_path, [{"id": "cus_1", "balance": -500}])
        parent_method = MagicMock(side_effect=AssertionError("the parent listing must not be paged"))
        nested_method = MagicMock(return_value=_list_object([{"id": "cbt_1"}]))

        rows = _run_nested_get_rows(
            nested_method,
            parent_method=parent_method,
            warehouse_parent=ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version()),
        )

        parent_method.assert_not_called()
        assert [row["id"] for row in rows] == ["cbt_1"]

    def test_both_parent_paths_emit_identical_rows(self, tmp_path):
        # Parity is the property that matters: the child's output must not depend on where its
        # parent rows came from, including the parent id stamped onto every row.
        customers = [{"id": "cus_1", "balance": -500}, {"id": "cus_2", "balance": 250}]
        uri = _write_customer_parent_table(tmp_path, customers)

        api_method, _ = _recording_nested_method()
        warehouse_method, _ = _recording_nested_method()

        api_rows = _run_nested_get_rows(api_method, parent_objects=customers)
        warehouse_rows = _run_nested_get_rows(
            warehouse_method,
            warehouse_parent=ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version()),
        )

        assert warehouse_rows == api_rows
        assert [row["customer"] for row in warehouse_rows] == ["cus_1", "cus_2"]

    def test_both_parent_paths_report_the_fan_out_size_and_where_it_came_from(self, tmp_path):
        # A webhook-maintained parent holds only what its drains delivered, so it can be missing
        # customers the API listing still returns. Comparing the fan-out size across the two parent
        # sources for one schema is the only signal for that, and it needs both a count and the
        # label naming which source produced it. `cus_zero` is ruled out by the skip predicate and
        # still counts, because the number has to mean the same thing on both sources.
        customers = [{"id": "cus_zero", "balance": 0}, {"id": "cus_credit", "balance": -500}]
        uri = _write_customer_parent_table(tmp_path, customers)
        api_logger = MagicMock()
        warehouse_logger = MagicMock()

        api_method, api_probed = _recording_nested_method()
        warehouse_method, warehouse_probed = _recording_nested_method()

        _run_nested_get_rows(
            api_method,
            parent_objects=customers,
            parent_has_nested=stripe_module._customer_might_have_balance_transactions,
            logger=api_logger,
        )
        _run_nested_get_rows(
            warehouse_method,
            parent_has_nested=stripe_module._customer_might_have_balance_transactions,
            warehouse_parent=ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version()),
            logger=warehouse_logger,
        )

        assert api_probed == warehouse_probed == ["cus_credit"]
        api_logger.info.assert_called_once_with(
            FANOUT_PARENT_ROWS_CONSUMED, parent_source="api", rows_total=2, resumed=False
        )
        warehouse_logger.info.assert_called_once_with(
            FANOUT_PARENT_ROWS_CONSUMED, parent_source="warehouse", rows_total=2, resumed=False
        )

    def test_the_skip_predicate_reads_the_balance_off_the_warehouse_row(self, tmp_path):
        # The projected `balance` column is what makes this conversion worth doing: without it
        # every customer would be probed, turning a listing-dominated run into one call each.
        customers = [
            {"id": "cus_zero", "balance": 0},
            {"id": "cus_credit", "balance": -500},
            {"id": "cus_unknown", "balance": None},
        ]
        uri = _write_customer_parent_table(tmp_path, customers)
        nested_method, probed = _recording_nested_method()

        _run_nested_get_rows(
            nested_method,
            parent_has_nested=stripe_module._customer_might_have_balance_transactions,
            warehouse_parent=ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version()),
        )

        assert probed == ["cus_credit", "cus_unknown"]

    def test_a_parent_deleted_since_the_snapshot_is_skipped(self, tmp_path):
        # The snapshot can name customers deleted upstream since the parent last synced. Their
        # child call 404s, and the sweep must carry on rather than failing the whole import.
        customers = [{"id": "cus_ok", "balance": -1}, {"id": "cus_gone", "balance": -1}]
        uri = _write_customer_parent_table(tmp_path, customers)

        nested_method, probed = _recording_nested_method(missing={"cus_gone"})

        rows = _run_nested_get_rows(
            nested_method,
            warehouse_parent=ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version()),
        )

        assert [row["id"] for row in rows] == ["cbt_cus_ok"]
        assert probed == ["cus_ok", "cus_gone"]

    def test_resume_state_records_the_scan_position_not_a_stripe_cursor(self, tmp_path):
        # A Stripe cursor names a place in Stripe's list ordering, which a parquet scan does not
        # have. Saving one here would resume the next run somewhere arbitrary.
        uri = _write_customer_parent_table(tmp_path, [{"id": "cus_1", "balance": -500}])
        manager = MagicMock()
        manager.can_resume.return_value = False

        _run_nested_get_rows(
            MagicMock(return_value=_list_object([{"id": "cbt_1"}])),
            resumable_source_manager=manager,
            warehouse_parent=ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version()),
        )

        saved = [call.args[0] for call in manager.save_state.call_args_list]
        assert saved, "the sweep must checkpoint at least once"
        assert all(state.starting_after is None for state in saved)
        assert all(state.warehouse_table_uri == uri for state in saved)
        assert all(state.warehouse_fragment_index is not None for state in saved)

    @parameterized.expand(
        [
            ("api_cursor", {"starting_after": "cus_1"}),
            (
                "another_table",
                {
                    "warehouse_fragment_index": 0,
                    "warehouse_row_offset": 1,
                    "warehouse_table_uri": "s3://elsewhere",
                    "warehouse_version": 0,
                },
            ),
            ("another_version", {"warehouse_fragment_index": 0, "warehouse_row_offset": 1, "warehouse_version": 99}),
        ]
    )
    def test_unusable_resume_state_restarts_the_sweep(self, _name, state_kwargs, tmp_path=None):
        # Delta versions restart at 0 when a table is rebuilt, so a position from another table
        # or version would skip rows the scan has never read. Restarting is the safe answer.
        import tempfile

        directory = Path(tempfile.mkdtemp())
        customers = [{"id": "cus_1", "balance": -1}, {"id": "cus_2", "balance": -1}]
        uri = _write_customer_parent_table(directory, customers)
        if "warehouse_table_uri" in state_kwargs and state_kwargs["warehouse_table_uri"] != "s3://elsewhere":
            state_kwargs["warehouse_table_uri"] = uri
        elif "warehouse_version" in state_kwargs and "warehouse_table_uri" not in state_kwargs:
            state_kwargs["warehouse_table_uri"] = uri

        manager = MagicMock()
        manager.can_resume.return_value = True
        manager.load_state.return_value = stripe_module.StripeResumeConfig(**state_kwargs)

        nested_method, _ = _recording_nested_method()
        rows = _run_nested_get_rows(
            nested_method,
            resumable_source_manager=manager,
            warehouse_parent=ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version()),
            can_resume=True,
        )

        assert [row["id"] for row in rows] == ["cbt_cus_1", "cbt_cus_2"]

    def test_a_matching_position_resumes_after_the_parent_it_names(self, tmp_path):
        customers = [{"id": "cus_1", "balance": -1}, {"id": "cus_2", "balance": -1}, {"id": "cus_3", "balance": -1}]
        uri = _write_customer_parent_table(tmp_path, customers)
        version = deltalake.DeltaTable(uri).version()
        manager = MagicMock()
        manager.can_resume.return_value = True
        manager.load_state.return_value = stripe_module.StripeResumeConfig(
            warehouse_fragment_index=0,
            warehouse_row_offset=1,
            warehouse_table_uri=uri,
            warehouse_version=version,
        )

        nested_method, _ = _recording_nested_method()
        logger = MagicMock()
        rows = _run_nested_get_rows(
            nested_method,
            resumable_source_manager=manager,
            warehouse_parent=ParentTableRef(uri=uri, version=version),
            can_resume=True,
            logger=logger,
        )

        assert [row["id"] for row in rows] == ["cbt_cus_2", "cbt_cus_3"]
        # A resumed attempt counts only the parents it walked, so its fan-out size is partial. The
        # line has to say so, or it reads as a warehouse parent that is missing rows.
        assert logger.info.call_args.kwargs["resumed"] is True

    @parameterized.expand(
        [
            ("flag_off", False, CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME),
            ("unconverted_endpoint", True, CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME),
        ]
    )
    def test_resolve_returns_nothing_when_the_warehouse_path_does_not_apply(self, _name, flag, endpoint):
        assert stripe_module._resolve_warehouse_parent(endpoint, 1, "source-1", flag) is None

    def test_an_unusable_parent_table_falls_back_to_the_api_path(self):
        # A soft dependency: a parent that cannot be read costs this run the optimization, never
        # the sync itself.
        with patch.object(stripe_module, "try_resolve_parent_table", return_value=None, create=True):
            with patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.warehouse_parent.try_resolve_parent_table",
                return_value=None,
            ):
                assert (
                    stripe_module._resolve_warehouse_parent(
                        CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME, 1, "source-1", True
                    )
                    is None
                )


class TestStripeNestedSweepResume:
    @pytest.mark.parametrize("from_warehouse", [False, True], ids=["api", "warehouse"])
    @pytest.mark.parametrize(
        "first_parent_rows,expected",
        [
            (["txn_1", "txn_2", "txn_3"], ["txn_1", "txn_2", "txn_3", "txn_4"]),
            (["txn_1", "txn_2"], ["txn_1", "txn_2", "txn_4"]),
        ],
        ids=["chunk_splits_a_parent", "chunk_ends_on_a_boundary"],
    )
    def test_interrupted_sweep_resumes_without_losing_or_repeating_rows(
        self, from_warehouse, first_parent_rows, expected, tmp_path
    ):
        customers = [{"id": "cus_1", "balance": -500}, {"id": "cus_2", "balance": -500}]
        nested_rows = {
            "cus_1": [{"id": row_id} for row_id in first_parent_rows],
            "cus_2": [{"id": "txn_4"}],
        }

        def _after(rows, cursor):
            if cursor is None:
                return rows
            return rows[[row["id"] for row in rows].index(cursor) + 1 :]

        def parent_method(params=None, **kwargs):
            return _list_object(_after(customers, (params or {}).get("starting_after")))

        def nested_method(customer=None, params=None):
            return _list_object(_after(nested_rows[customer], (params or {}).get("starting_after")))

        warehouse_parent = None
        if from_warehouse:
            uri = _write_customer_parent_table(tmp_path, customers)
            warehouse_parent = ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version())

        resource = StripeNestedResource(
            method=nested_method,
            nested_parent_param="customer",
            parent_id="id",
            parent=StripeResource(method=parent_method),
            parent_name=CUSTOMER_RESOURCE_NAME,
        )

        def run(manager):
            collected: list[dict] = []
            staged: list[Any] = []
            committed: list[tuple[int, Any]] = []
            manager.save_state.side_effect = staged.append
            with (
                patch.object(stripe_module, "StripeClient"),
                patch.object(stripe_module, "STRIPE_CHUNK_SIZE", 2),
                patch.object(
                    stripe_module,
                    "_build_resources",
                    return_value={CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME: resource},
                ),
            ):
                for table in get_rows(
                    api_key="sk_test_123",
                    endpoint=CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME,
                    account_id=None,
                    db_incremental_field_last_value=None,
                    db_incremental_field_earliest_value=None,
                    logger=MagicMock(),
                    resumable_source_manager=manager,
                    api_version=STRIPE_API_VERSION_ACACIA,
                    warehouse_parent=warehouse_parent,
                ):
                    collected.extend(table.to_pylist())
                    if staged:
                        committed.append((len(collected), staged[-1]))
                        staged.clear()
            return collected, committed

        killed = MagicMock()
        killed.can_resume.return_value = False
        all_rows, committed = run(killed)
        rows_written, crash_state = committed[0]

        restarted = MagicMock()
        restarted.can_resume.return_value = True
        restarted.load_state.return_value = crash_state
        resumed_rows, _ = run(restarted)

        assert [row["id"] for row in all_rows[:rows_written] + resumed_rows] == expected

    @pytest.mark.parametrize("from_warehouse", [False, True], ids=["api_run", "warehouse_run"])
    def test_a_nested_cursor_saved_by_the_other_path_is_discarded(self, from_warehouse, tmp_path):
        customers = [{"id": "cus_1", "balance": -500}]
        uri = _write_customer_parent_table(tmp_path, customers)
        nested_params: list[dict] = []

        def nested_method(customer=None, params=None):
            nested_params.append(params or {})
            return _list_object([{"id": "txn_1"}])

        stale = (
            stripe_module.StripeResumeConfig(
                starting_after="cus_0", nested_parent_id="cus_1", nested_starting_after="txn_9"
            )
            if from_warehouse
            else stripe_module.StripeResumeConfig(
                nested_parent_id="cus_1",
                nested_starting_after="txn_9",
                warehouse_fragment_index=0,
                warehouse_row_offset=0,
                warehouse_table_uri="s3://somewhere-else",
                warehouse_version=0,
            )
        )
        manager = MagicMock()
        manager.can_resume.return_value = True
        manager.load_state.return_value = stale

        rows = _run_nested_get_rows(
            nested_method,
            parent_objects=customers,
            warehouse_parent=(
                ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version()) if from_warehouse else None
            ),
            resumable_source_manager=manager,
            can_resume=True,
        )

        assert "starting_after" not in nested_params[0]
        assert [row["id"] for row in rows] == ["txn_1"]


class _PipelineAroundTheSweep:
    """Stands in for the pipeline and the resumable source manager around the Stripe source.

    It holds the two behaviours the duplicate rows came from: a cursor commits only after the
    table it covers is written, and an attempt that finds resume state appends to what earlier
    attempts wrote, while an attempt that finds none overwrites the table.
    """

    def __init__(self) -> None:
        self.table: list[dict] = []
        self.committed: Optional[stripe_module.StripeResumeConfig] = None
        self._staged: Optional[stripe_module.StripeResumeConfig] = None

    def can_resume(self) -> bool:
        return self.committed is not None

    def load_state(self) -> Optional[stripe_module.StripeResumeConfig]:
        return self.committed

    def save_state(self, state: stripe_module.StripeResumeConfig) -> None:
        self._staged = state

    def clear_state(self) -> None:
        self.committed = None
        self._staged = None

    def safe_point(self) -> None:
        pass

    def run_attempt(self, resolved: ParentTableRef, nested_method, interrupt_after_tables: Optional[int] = None):
        resource = StripeNestedResource(
            method=nested_method,
            nested_parent_param="customer",
            parent_id="id",
            parent=StripeResource(method=MagicMock(side_effect=AssertionError("the listing must not be paged"))),
            parent_name=CUSTOMER_RESOURCE_NAME,
        )
        webhooks = MagicMock(spec=WebhookSourceManager)
        webhooks.webhook_enabled = mock.AsyncMock(return_value=False)
        with (
            patch.object(stripe_module, "StripeClient"),
            patch.object(stripe_module, "STRIPE_CHUNK_SIZE", 1),
            patch.object(
                stripe_module, "_build_resources", return_value={CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME: resource}
            ),
            patch.object(stripe_module, "_resolve_warehouse_parent", return_value=resolved),
        ):
            response = stripe_module.stripe_source(
                api_key="sk_test_123",
                account_id=None,
                endpoint=CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME,
                db_incremental_field_last_value=None,
                db_incremental_field_earliest_value=None,
                logger=MagicMock(),
                resumable_source_manager=cast(Any, self),
                webhook_source_manager=webhooks,
                api_version=STRIPE_API_VERSION_ACACIA,
                team_id=1,
                source_id="source-1",
                use_warehouse_parent=True,
            )
            # The pipeline asks only after the source is built, which is the source's last chance
            # to drop resume state it will not honour.
            if not self.can_resume():
                self.table = []
            items = response.items()
            for written, table in enumerate(items, start=1):
                self.table.extend(table.to_pylist())
                if self._staged is not None:
                    self.committed, self._staged = self._staged, None
                if interrupt_after_tables is not None and written >= interrupt_after_tables:
                    items.close()
                    return


def _paging_nested_method():
    """A nested list method that honours `starting_after`, as Stripe does, and records each call.

    A resumed sweep re-enters the parent it was paginating with a cursor into that parent's own
    pages, so a fake that ignored the cursor would duplicate a row the real API would not return.
    """
    calls: list[tuple[str, Optional[str]]] = []

    def _nested(customer, params):
        cursor = params.get("starting_after")
        calls.append((customer, cursor))
        return _list_object([] if cursor == f"cbt_{customer}" else [{"id": f"cbt_{customer}"}])

    return _nested, calls


class TestStripeWarehouseResumeAcrossParentVersions:
    """A resumed `CustomerBalanceTransaction` run whose parent table committed since the last attempt.

    The Customer schema is webhook-synced, so its Delta table gains a version every drain, and
    each attempt of a long sweep pins whichever version is newest when it starts.
    """

    _CUSTOMERS = [{"id": "cus_1", "balance": -1}, {"id": "cus_2", "balance": -1}, {"id": "cus_3", "balance": -1}]

    def _interrupted_run(self, tmp_path) -> tuple[_PipelineAroundTheSweep, str, ParentTableRef]:
        uri = _write_customer_parent_table(tmp_path, self._CUSTOMERS)
        pinned = ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version())
        pipeline = _PipelineAroundTheSweep()
        nested_method, _ = _paging_nested_method()
        pipeline.run_attempt(pinned, nested_method, interrupt_after_tables=1)
        assert [row["id"] for row in pipeline.table] == ["cbt_cus_1"]
        deltalake.write_deltalake(
            uri,
            pa.table({"id": [c["id"] for c in self._CUSTOMERS], "balance": [-1, -2, -1]}),
            mode="overwrite",
        )
        return pipeline, uri, ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version())

    def test_the_resumed_attempt_continues_on_the_version_it_checkpointed_against(self, tmp_path):
        pipeline, _uri, newest = self._interrupted_run(tmp_path)
        nested_method, calls = _paging_nested_method()

        pipeline.run_attempt(newest, nested_method)

        assert [row["id"] for row in pipeline.table] == ["cbt_cus_1", "cbt_cus_2", "cbt_cus_3"]
        assert calls == [("cus_1", "cbt_cus_1"), ("cus_2", None), ("cus_3", None)]

    def test_a_checkpoint_too_old_to_read_restarts_as_a_fresh_attempt(self, tmp_path):
        pipeline, _uri, newest = self._interrupted_run(tmp_path)
        nested_method, calls = _paging_nested_method()

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.warehouse_parent.MAX_SNAPSHOT_ROLLBACK",
            timedelta(0),
        ):
            pipeline.run_attempt(newest, nested_method)

        assert [row["id"] for row in pipeline.table] == ["cbt_cus_1", "cbt_cus_2", "cbt_cus_3"]
        assert calls == [("cus_1", None), ("cus_2", None), ("cus_3", None)]

    def test_a_lost_file_of_the_checkpointed_version_restarts_the_next_attempt_fresh(self, tmp_path):
        pipeline, uri, newest = self._interrupted_run(tmp_path)
        current_files = set(deltalake.DeltaTable(uri).file_uris())
        for file_uri in set(deltalake.DeltaTable(uri, version=newest.version - 1).file_uris()) - current_files:
            Path(file_uri).unlink()

        with pytest.raises(WarehouseParentSnapshotFileMissingError):
            pipeline.run_attempt(newest, _paging_nested_method()[0])

        nested_method, calls = _paging_nested_method()
        pipeline.run_attempt(newest, nested_method)

        assert [row["id"] for row in pipeline.table] == ["cbt_cus_1", "cbt_cus_2", "cbt_cus_3"]
        assert calls == [("cus_1", None), ("cus_2", None), ("cus_3", None)]

    def test_a_rebuilt_parent_table_restarts_as_a_fresh_attempt(self, tmp_path):
        pipeline, uri, _newest = self._interrupted_run(tmp_path)
        shutil.rmtree(uri)
        _write_customer_parent_table(tmp_path, self._CUSTOMERS)
        deltalake.write_deltalake(uri, pa.table({"id": ["cus_4"], "balance": [-1]}), mode="append")
        nested_method, calls = _paging_nested_method()

        pipeline.run_attempt(ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version()), nested_method)

        assert sorted(row["id"] for row in pipeline.table) == ["cbt_cus_1", "cbt_cus_2", "cbt_cus_3", "cbt_cus_4"]
        assert all(cursor is None for _customer, cursor in calls)

    @pytest.mark.parametrize(
        "parent_path,state",
        [
            ("warehouse", stripe_module.StripeResumeConfig(starting_after="cus_1")),
            (
                "warehouse",
                stripe_module.StripeResumeConfig(
                    warehouse_fragment_index=0,
                    warehouse_row_offset=1,
                    warehouse_table_uri="s3://elsewhere",
                    warehouse_version=0,
                ),
            ),
            (
                "api",
                stripe_module.StripeResumeConfig(
                    warehouse_fragment_index=0,
                    warehouse_row_offset=1,
                    warehouse_table_uri="s3://elsewhere",
                    warehouse_version=0,
                ),
            ),
        ],
        ids=["api_cursor_on_the_warehouse_path", "another_table", "warehouse_position_on_the_api_path"],
    )
    def test_resume_state_the_sweep_cannot_honour_is_dropped_before_the_pipeline_reads_it(
        self, parent_path, state, tmp_path
    ):
        uri = _write_customer_parent_table(tmp_path, self._CUSTOMERS)
        resolved = ParentTableRef(uri=uri, version=deltalake.DeltaTable(uri).version())
        manager = MagicMock()
        manager.can_resume.return_value = True
        manager.load_state.return_value = state

        reconciled, _table_id = stripe_module._reconcile_warehouse_resume(
            CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME,
            resolved if parent_path == "warehouse" else None,
            manager,
            MagicMock(),
        )

        manager.clear_state.assert_called_once()
        assert reconciled == (resolved if parent_path == "warehouse" else None)

    @pytest.mark.parametrize(
        "endpoint,state",
        [
            (CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME, stripe_module.StripeResumeConfig(starting_after="cus_1")),
            (
                CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME,
                stripe_module.StripeResumeConfig(
                    warehouse_fragment_index=0,
                    warehouse_row_offset=1,
                    warehouse_table_uri="s3://x",
                    warehouse_version=0,
                ),
            ),
        ],
        ids=["api_cursor_on_the_api_path", "unconverted_endpoint"],
    )
    def test_resume_state_the_sweep_honours_is_kept(self, endpoint, state):
        manager = MagicMock()
        manager.can_resume.return_value = True
        manager.load_state.return_value = state

        stripe_module._reconcile_warehouse_resume(endpoint, None, manager, MagicMock())

        manager.clear_state.assert_not_called()
