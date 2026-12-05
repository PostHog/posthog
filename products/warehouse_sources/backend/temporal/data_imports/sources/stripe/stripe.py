import os
import re
import time
import inspect
import itertools
import dataclasses
from collections.abc import AsyncGenerator, Callable, Generator, Iterable, Iterator, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Optional, Union, cast, get_args, get_type_hints
from urllib.parse import urlsplit

import orjson
import stripe as stripe_lib
import pyarrow as pa
import requests
from asgiref.sync import async_to_sync
from stripe import ListObject, RequestsClient, StripeClient
from stripe._base_address import BaseAddresses
from stripe._webhook_endpoint_service import WebhookEndpointService
from structlog.types import FilteringBoundLogger

from posthog.dataclasses import frozen
from posthog.temporal.common.logger import get_logger

from products.warehouse_sources.backend.models.external_table_definitions import (
    external_tables,
    get_dlt_mapping_for_external_table,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import table_from_py_list
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.batcher import Batcher
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ExternalWebhookInfo,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSyncResult,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.batching import DEFAULT_BATCH_ROW_LIMIT
from products.warehouse_sources.backend.temporal.data_imports.sources.common.fanout_telemetry import (
    log_fanout_parent_rows_consumed,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.http import make_tracked_session
from products.warehouse_sources.backend.temporal.data_imports.sources.common.resumable import ResumableSourceManager
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_events import (
    WebhookEvent,
    WebhookEvents,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_s3 import (
    WebhookFallback,
    WebhookSourceManager,
)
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
    COUPON_RESOURCE_NAME,
    CREDIT_NOTE_LINE_ITEM_RESOURCE_NAME,
    CREDIT_NOTE_RESOURCE_NAME,
    CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME,
    CUSTOMER_HAS_PAYMENT_METHOD_FIELD,
    CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME,
    CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME,
    CUSTOMER_RESOURCE_NAME,
    DISPUTE_RESOURCE_NAME,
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
    PAYMENT_INTENT_RESOURCE_NAME,
    PAYMENT_LINK_RESOURCE_NAME,
    PAYOUT_RESOURCE_NAME,
    PLAN_RESOURCE_NAME,
    PRICE_RESOURCE_NAME,
    PRODUCT_RESOURCE_NAME,
    PROMOTION_CODE_RESOURCE_NAME,
    QUOTE_RESOURCE_NAME,
    REFUND_RESOURCE_NAME,
    RESOURCE_TO_STRIPE_WEBHOOK_EVENT,
    REVIEW_RESOURCE_NAME,
    SETUP_ATTEMPT_RESOURCE_NAME,
    SETUP_INTENT_RESOURCE_NAME,
    SHIPPING_RATE_RESOURCE_NAME,
    STRIPE_V2_MONEY_MANAGEMENT_VERSIONS,
    SUBSCRIPTION_ITEM_RESOURCE_NAME,
    SUBSCRIPTION_RESOURCE_NAME,
    SUBSCRIPTION_SCHEDULE_RESOURCE_NAME,
    TAX_ID_RESOURCE_NAME,
    TAX_RATE_RESOURCE_NAME,
    TOPUP_RESOURCE_NAME,
    TRANSFER_RESOURCE_NAME,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.custom import (
    ClientFactory,
    CreditNoteListWithAllLines,
    InvoiceListWithAllLines,
    PacedClientFactory,
    RateLimitCallback,
    WebhookObjectRefetcher,
    WebhookRefetch,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.settings import (
    APPEND_ONLY_INCREMENTAL_FIELDS,
    DEFAULT_PRIMARY_KEYS,
    NON_PARTITIONED_ENDPOINTS,
    PRIMARY_KEYS,
    V2_LIST_PATHS,
    WAREHOUSE_PARENT_FANOUT,
    WEBHOOK_ONLY_ENDPOINTS,
)

if TYPE_CHECKING:
    # Type-only: importing the reader eagerly would pull deltalake/pyarrow into every Stripe
    # import, and it is only needed when a warehouse-parent sweep actually runs.
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.warehouse_parent import (
        ParentTableRef,
        ScanPosition,
    )

LOGGER = get_logger(__name__)
DEFAULT_LIMIT = 100
# Stripe's v2 Money Management list endpoints (V2_LIST_PATHS) cap `limit` at 50, unlike the v1
# lists' 100 — requesting DEFAULT_LIMIT against one raises "Limit must be between 1 and 50".
V2_LIST_PAGE_LIMIT = 50
# Subscriptions are fetched with two levels of `expand` (subscription discounts and per-line-item
# discounts), so each object is far larger than a typical Stripe resource. A full page of 100 such
# objects can grow past the size that reliably transfers intact, and the response then arrives
# truncated mid-stream — the SDK only discovers the bad body while JSON-decoding it, after its retry
# loop, and re-fetching the identical oversized page just truncates again. A smaller page keeps each
# response well within transferable size; _is_truncated_stripe_list_response stays as a backstop for
# genuinely transient cuts.
SUBSCRIPTION_PAGE_LIMIT = 20

# Small write batch so each chunk (and its durable `earliest` watermark) commits well inside the heartbeat window, letting a large backfill make progress every attempt.
STRIPE_CHUNK_SIZE = 1000

# How many parents a nested sweep may walk before it records its position, independent of whether
# any rows were produced. `STRIPE_CHUNK_SIZE` already checkpoints a sweep that is finding data, but
# it measures rows, not parents: a sparse nested resource (CustomerPaymentMethod over a customer
# base where few have a stored payment method) spends one API call per parent and produces almost
# nothing, so thousands of parents can pass between chunks — and every pod death throws that walk
# away. Counting parents bounds the work a restart repeats no matter how sparse the data is.
NESTED_SWEEP_CHECKPOINT_PARENTS = 5000
# The same checkpoint also fires after this much time, because 5000 parents at one API call each can
# take long enough that a worker shutdown waits on the sweep instead of handing it off.
NESTED_SWEEP_CHECKPOINT_SECONDS = 60.0

# An incremental read that is far behind stops after this long, and the run completes. Import
# workers restart often, and a run that a restart interrupts loses its rows, so a longer read
# finishes less often. A read that is not behind ends long before this.
INCREMENTAL_RUN_SECONDS = 15 * 60

# Stripe can list an object some seconds after the second in its `created`, and the next run reads
# only seconds after the watermark. A run that tracks the watermark reads only seconds at least this
# old, so a late object lands in a second that no run has read yet.
INCREMENTAL_SETTLE_SECONDS = 60

_JSON_WHITESPACE = frozenset(b" \t\n\r\f\v")
_OPEN_BRACE = ord("{")
_CLOSE_BRACE = ord("}")


def _is_retryable_connection_reset(error: stripe_lib.APIConnectionError) -> bool:
    """A connection reset *mid-response* surfaces from ``requests`` as a ``ChunkedEncodingError``
    (the body stream broke after the headers arrived). Stripe's ``_handle_request_error`` only
    flags ``Timeout`` and ``ConnectionError`` as retryable, so it wraps this in an
    ``APIConnectionError`` with ``should_retry=False`` and the SDK gives up — the error then
    propagates straight out of ``auto_paging_iter`` and fails the whole import. The reset is
    transient and our reads are idempotent list/GET calls, so it is safe to retry within the SDK's
    bounded backoff. Matching ``ChunkedEncodingError`` (not ``SSLError`` or other
    ``RequestException``\\ s the SDK also declines) keeps this scoped to the mid-stream drop."""
    return isinstance(error.__cause__, requests.exceptions.ChunkedEncodingError)


def _trimmed_body_bounds(body: Any) -> Optional[tuple[bytes, int, int]]:
    """Return ``body`` as bytes plus the indices of its first and last non-whitespace byte, or
    None when ``body`` isn't str/bytes or is empty/all-whitespace.

    `_should_retry` runs on every successful list page during a sync, so the callers scan the head
    and tail in place rather than `raw.strip()`-ing a full-body copy; this shares that decode-and-
    trim step so each shape check differs only in the byte comparison that matters."""
    if isinstance(body, str):
        raw: bytes = body.encode("utf-8", "ignore")
    elif isinstance(body, bytes):
        raw = body
    else:
        return None
    start = 0
    end = len(raw) - 1
    while start <= end and raw[start] in _JSON_WHITESPACE:
        start += 1
    while end >= start and raw[end] in _JSON_WHITESPACE:
        end -= 1
    if start > end:
        return None
    return raw, start, end


def _head_mentions_list_object(raw: bytes, start: int) -> bool:
    """Whether the object's head declares ``"object": "list"``. Matches the specific field, not
    just the tokens "object" and "list" appearing anywhere — otherwise a single-object response
    with "list" in a URL or type (e.g. `"type": "list.updated"`) would look like a list read."""
    head = raw[start : start + 64]
    return b'"object": "list"' in head or b'"object":"list"' in head


def _is_truncated_stripe_list_response(body: Any) -> bool:
    """True when ``body`` is a Stripe ``list`` response cut off before its closing brace.

    A complete Stripe JSON response always ends in ``}``. A list body that opens but never closes
    is a mid-stream truncation — a proxy or connection drop that still returned a 2xx with a
    short body. Stripe only notices while decoding it (in ``_interpret_response``, after the SDK's
    network-retry loop), where it raises ``APIError: Invalid response body from API`` straight out
    of ``get_rows``/``auto_paging_iter`` and fails the whole import.

    Scoped to list responses — every bulk read we make is an idempotent ``.list()`` call — so the
    retry never re-issues a non-idempotent webhook write, whose responses are single objects.
    """
    bounds = _trimmed_body_bounds(body)
    if bounds is None:
        return False
    raw, start, end = bounds
    if raw[start] != _OPEN_BRACE or raw[end] == _CLOSE_BRACE:
        return False
    return _head_mentions_list_object(raw, start)


def _is_truncated_json_object(body: Any) -> bool:
    """True when ``body`` opens a JSON object but never closes it. API v2 lists carry no
    ``"object": "list"`` marker, so this is the only shape check that applies to them."""
    bounds = _trimmed_body_bounds(body)
    if bounds is None:
        return False
    raw, start, end = bounds
    return raw[start] == _OPEN_BRACE and raw[end] != _CLOSE_BRACE


def _is_non_list_stripe_response(body: Any) -> bool:
    """True when ``body`` is a *complete* JSON object that is not a Stripe ``list``.

    Every bulk read we make is an idempotent ``.list()`` call, whose body is always
    ``{"object": "list", ...}``. A 2xx whose body parses cleanly but omits that marker is a
    corrupted/misrouted response (e.g. a proxy returning a different object). Stripe's SDK doesn't
    validate the shape — it builds a plain ``StripeObject`` and ``auto_paging_iter`` then blows up
    on the missing ``is_empty`` property (``KeyError: 'is_empty'``) straight out of ``get_rows``,
    failing the whole import instead of surfacing a retryable error.

    Distinct from ``_is_truncated_stripe_list_response`` (an unclosed list body): here the object
    is closed, so we require a trailing ``}``. Callers must gate this on GET requests so a
    single-object write response is never mistaken for a corrupt list read.
    """
    bounds = _trimmed_body_bounds(body)
    if bounds is None:
        return False
    raw, start, end = bounds
    # A complete JSON object opens with `{` and closes with `}`; anything else is a truncation
    # (handled above) or a non-object body (which fails JSON decode in the SDK, not here).
    if raw[start] != _OPEN_BRACE or raw[end] != _CLOSE_BRACE:
        return False
    return not _head_mentions_list_object(raw, start)


# Tries a 429 gets before it fails the request; the other retryable errors keep `max_network_retries`.
RATE_LIMIT_RETRIES = 5


def _retry_after_seconds(headers: Mapping[str, str]) -> Optional[float]:
    try:
        return float(headers["retry-after"])
    except (KeyError, ValueError):
        return None


class _RateLimitRetryingRequestsClient(RequestsClient):
    """Stripe's SDK retries 409/5xx (and whatever ``Stripe-Should-Retry`` advises) but never
    retries 429s on its own — ``_should_retry`` excludes them. A rate limit during a large sync,
    most often while ``auto_paging_iter`` lazily fetches the next page, therefore propagates
    straight out of ``get_rows`` and fails the whole import activity.

    Opt 429 into the SDK's existing ``Retry-After``-aware exponential backoff so transient rate
    limits are absorbed in-process (bounded by ``RATE_LIMIT_RETRIES``) instead of crashing the
    run. We also retry a connection reset that drops the response mid-body (the SDK declines it,
    see ``_is_retryable_connection_reset``), a 2xx whose list body was truncated mid-stream (Stripe
    surfaces the latter as a JSON decode failure only after the SDK's retry loop), and a 2xx GET
    whose body parses cleanly but isn't a Stripe list — the SDK builds a plain ``StripeObject`` and
    ``auto_paging_iter`` then crashes on the missing ``is_empty`` property. Our Stripe reads are
    list/GET calls, so retrying them is idempotent."""

    # Records the method of the in-flight request so `_should_retry` (whose signature omits it) can
    # scope the non-list-body retry to reads, never a single-object write response.
    _last_request_method: str = ""
    _last_request_is_v2: bool = False

    def __init__(
        self,
        *args: Any,
        on_rate_limited: Optional[RateLimitCallback] = None,
        before_request: Optional[Callable[[], None]] = None,
        expects_lists: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._on_rate_limited = on_rate_limited
        self._before_request = before_request
        # A client that also retrieves single objects cannot treat a non-list GET body as corrupt.
        self._expects_lists = expects_lists

    def request(  # type: ignore[override]  # mirrors RequestsClient.request, which already narrows HTTPClient's (str→bytes)
        self,
        method: str,
        url: str,
        headers: Optional[Mapping[str, str]],
        post_data: Any = None,
    ) -> tuple[bytes, int, Mapping[str, str]]:
        self._last_request_method = (method or "").lower()
        self._last_request_is_v2 = urlsplit(url).path.startswith("/v2/")
        if self._before_request is not None:
            self._before_request()
        return super().request(method, url, headers, post_data)

    def _should_retry(
        self,
        response: Optional[tuple[Any, int, Optional[Mapping[str, str]]]],
        api_connection_error: Optional[stripe_lib.APIConnectionError],
        num_retries: int,
        max_network_retries: Optional[int],
    ) -> bool:
        if response is not None and response[1] == 429:
            # A throttle gets its own, larger budget so it is absorbed here, with the SDK's
            # Retry-After-aware backoff, before it costs a Temporal attempt. The pool that owns this
            # client hears about it first so every worker slows down, not only the one that was hit.
            headers = response[2] or {}
            if self._on_rate_limited is not None:
                self._on_rate_limited(_retry_after_seconds(headers))
            if str(headers.get("stripe-should-retry", "")).lower() == "false":
                return False
            return num_retries < RATE_LIMIT_RETRIES
        if super()._should_retry(response, api_connection_error, num_retries, max_network_retries):
            return True
        # The base logic already enforced the retry budget and declined; the cases it leaves on the
        # table are a 2xx with a truncated or non-list body (the SDK only fails on either later —
        # while parsing, or on `.is_empty` during pagination) and a connection reset that drops the
        # response mid-body — all safe to retry on our idempotent list/GET calls.
        if num_retries >= (max_network_retries or 0):
            return False
        if response is None:
            return api_connection_error is not None and _is_retryable_connection_reset(api_connection_error)
        body, status_code, _ = response
        if not (200 <= status_code < 300):
            return False
        if self._last_request_is_v2:
            return self._last_request_method == "get" and _is_truncated_json_object(body)
        if _is_truncated_stripe_list_response(body):
            return True
        # A complete but non-list body identifies a corrupt list read only for a GET — a write
        # (webhook create/update/delete) legitimately returns a single object, so gate on method.
        return self._expects_lists and self._last_request_method == "get" and _is_non_list_stripe_response(body)


def _tracked_stripe_http_client(
    on_rate_limited: Optional[RateLimitCallback] = None,
    before_request: Optional[Callable[[], None]] = None,
    expects_lists: bool = True,
) -> RequestsClient:
    """Wrap a tracked `requests.Session` in Stripe's `RequestsClient` so every
    Stripe SDK call participates in our HTTP logging, metrics, and sample capture.

    Uses a subclass that additionally retries 429 rate limits and truncated list responses via the
    SDK's built-in backoff, and reports each 429 to `on_rate_limited`."""
    return _RateLimitRetryingRequestsClient(
        session=make_tracked_session(),
        on_rate_limited=on_rate_limited,
        before_request=before_request,
        expects_lists=expects_lists,
    )


def _clean_stripe_error_message(msg: str) -> str:
    """Collapse the long redacted middle of a restricted API key ('rk_live_********...****gbeftZ')
    so the error message stays short enough to render in a frontend toast. The prefix and
    suffix Stripe leaves visible are enough to identify the key in support escalations."""
    # Stripe redacts ~80 chars with `*`. Anything 5+ in a row is the redaction, never legitimate.
    return re.sub(r"\*{5,}", "***", msg)


def _call_stripe(method: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Invoke a Stripe SDK list method and rewrite any StripeError it raises with a cleaned
    message — primarily collapsing the long asterisk run from redacted restricted keys.

    Re-raises the same exception instance (so framework-level non-retryable error matching on
    `"PermissionError"` etc. continues to work) but with a shorter, frontend-friendly message
    that still preserves the actionable detail Stripe surfaces (which scope is missing).

    The message is mutated in place rather than reconstructed: StripeError subclasses have
    differing constructor signatures (e.g. InvalidRequestError requires a positional `param`),
    so `type(e)(message=...)` would itself raise a TypeError and mask the original error.
    """
    try:
        return method(*args, **kwargs)
    except stripe_lib.StripeError as e:
        cleaned = _clean_stripe_error_message(e._message or "")
        e._message = cleaned
        e.args = (cleaned,)
        raise


def _iter_cleaning_errors(objects: Iterable[Any]) -> Generator[Any]:
    """Iterate a Stripe listing and clean errors raised while it pages, as `_call_stripe` does.

    A listing wrapper such as `InvoiceListWithAllLines` makes its first request only when it is
    iterated, so `_call_stripe` around the method call never sees that request's error.
    """
    iterator = iter(objects)
    try:
        while True:
            try:
                obj = _call_stripe(next, iterator)
            except StopIteration:
                return
            yield obj
    finally:
        # Close the inner generator now, so a listing wrapper shuts down its thread pool.
        close = getattr(iterator, "close", None)
        if close is not None:
            close()


def _is_stripe_resource_missing_error(error: stripe_lib.StripeError) -> bool:
    """True for Stripe's ``resource_missing`` 404 — e.g. a customer deleted between when we
    listed it and when we fetched its nested resources. The object is genuinely gone, so the
    caller can skip it instead of failing the whole sync."""
    return getattr(error, "code", None) == "resource_missing"


def _coerce_incremental_cursor(value: Any) -> Optional[int]:
    """Coerce a stored incremental watermark to the Unix-timestamp int that Stripe object
    `created`/`date` fields are. The persisted watermark can come back as a numeric string, so
    comparing it directly against the int field raises `'<=' not supported between instances of
    'int' and 'str'`. Returns None when the value can't be read as an int, so the caller skips
    the cursor comparison rather than crashing."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _stripe_base_addresses() -> BaseAddresses:
    # Redirect Stripe API calls to a local mock (e.g. STRIPE_API_BASE=http://localhost:12111)
    # when running the stripe-mock dev service. No-op in production where the var is unset.
    base = os.environ.get("STRIPE_API_BASE")
    return BaseAddresses(api=base) if base else BaseAddresses()


@dataclasses.dataclass
class StripeResource:
    method: Callable[..., ListObject[Any]]
    params: dict[str, Any] = dataclasses.field(default_factory=dict)


@frozen
class StripeNestedResource:
    method: Callable[..., ListObject[Any]]
    nested_parent_param: str
    parent_id: str
    parent: StripeResource
    parent_name: str = ""
    params: dict[str, Any] = dataclasses.field(default_factory=dict)
    # Optional builder for request params that depend on fields of the parent object beyond its id
    # (e.g. the credit balance summary needs the grant's customer as well as the grant id). Merged
    # over the resource's static params; unset for every resource keyed solely by the parent id.
    nested_params_from_parent: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None
    # Optional predicate over a parent object. When set and it returns False, we skip the nested
    # API call for that parent entirely. Stripe has no top-level list for these nested resources, so
    # the default behaviour fans out one call per parent — most of which return nothing. A cheap
    # signal already present on the parent object lets us avoid the calls that can't yield data.
    parent_has_nested: Optional[Callable[[dict[str, Any]], bool]] = None
    # Optional parent field that Stripe serves only to accounts it grants access to. When the caller
    # turns it on, the parent listing asks for it with `expand[]=data.<field>`, and
    # `parent_has_nested` reads it. Stripe answers an account without access with a 400, so the
    # sweep then lists the parents again without the expand, and `parent_has_nested` must treat a
    # missing field as "might have nested data".
    parent_gated_expand_field: Optional[str] = None
    # Optional per-row rewrite applied to each nested row (after the parent id is stamped, before
    # secret scrubbing). The history table uses it to stamp its observation-metadata columns onto
    # the seed sweep's rows.
    row_transform: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None
    # Optional reader for nested rows the parent listing already carries. When set, the sweep takes
    # the rows from each parent object and sends no per-parent request to `method`.
    nested_from_parent: Optional[Callable[[dict[str, Any]], Iterable[Any]]] = None


def _embedded_lines(parent: dict[str, Any]) -> list[Any]:
    """The `lines` list of an invoice or credit note. The listings that feed the line item tables
    fetch every line of an object above the 10 that Stripe embeds, so this is the complete list."""
    lines = parent.get("lines")
    return list(lines.get("data") or []) if lines else []


def _objects_after(objects: Iterable[Any], starting_after: Optional[str]) -> Iterator[Any]:
    """`objects` after the one with id `starting_after`, as a `starting_after` cursor pages a list.

    When the cursor object is gone, every object is kept: reading a row twice is safer than dropping
    the rows that followed it.
    """
    if starting_after is None:
        yield from objects
        return
    objects = list(objects)
    ids = [obj.get("id") for obj in objects]
    start = ids.index(starting_after) + 1 if starting_after in ids else 0
    yield from objects[start:]


class _SingleObjectList:
    """Presents one retrieved Stripe object through the ``auto_paging_iter`` interface every other
    resource in ``_build_resources`` exposes, so a retrieve-only endpoint rides the same fan-out
    path as the list endpoints instead of needing its own branch in ``get_rows``."""

    def __init__(self, obj: Any) -> None:
        self._obj = obj

    def auto_paging_iter(self):
        yield self._obj


class _V2ListPage:
    """A fetched API v2 list page behind the ``auto_paging_iter`` interface of the v1 lists.

    API v2 pages by following `next_page_url`, not by object-id cursors, so the first page is
    requested up front (a probe surfaces its error there) and later pages are fetched lazily.
    """

    def __init__(self, client: StripeClient, page: dict[str, Any]) -> None:
        self._client = client
        self._page = page

    def auto_paging_iter(self) -> Iterator[dict[str, Any]]:
        page = self._page
        while True:
            data = page.get("data")
            # A page without `data` is a corrupt response, not the end of the list. Raise so the sync
            # retries rather than finishing with a truncated table.
            if not isinstance(data, list):
                raise stripe_lib.APIError("Stripe returned an API v2 list page without a data array")
            yield from data
            next_page_url = page.get("next_page_url")
            if not next_page_url:
                return
            page = self._client.raw_request("get", next_page_url).data


def _v2_lister(client: StripeClient, path: str) -> Callable[..., ListObject[Any]]:
    def _list(params: dict[str, Any]) -> ListObject[Any]:
        return cast(ListObject[Any], _V2ListPage(client, client.raw_request("get", path, limit=params["limit"]).data))

    return _list


def _credit_balance_summary_lister(client: StripeClient) -> Callable[..., ListObject[Any]]:
    """`/v1/billing/credit_balance_summary` is a retrieve, not a list: it returns the balance for one
    customer under a required `filter`. We scope it to a single credit grant so each row is the
    current balance of a grant we already sync."""

    def _retrieve(credit_grant: str, params: dict[str, Any]) -> ListObject[Any]:
        summary = client.billing.credit_balance_summary.retrieve(
            params={
                "customer": params["customer"],
                "filter": {"type": "credit_grant", "credit_grant": credit_grant},
            }
        )
        return cast(ListObject[Any], _SingleObjectList(summary))

    return _retrieve


def _credit_grant_customer_params(credit_grant: dict[str, Any]) -> dict[str, Any]:
    return {"customer": credit_grant.get("customer")}


def _credit_balance_transaction_lister(client: StripeClient) -> Callable[..., ListObject[Any]]:
    """`/v1/billing/credit_balance_transactions` requires a `customer` filter — like credit balance
    summary, it has no unscoped list. Scope it to a single credit grant (also filtering on
    `credit_grant` so a customer with several grants doesn't return the same transaction once per
    grant) so each row is a transaction against a grant we already sync."""

    def _list(credit_grant: str, params: dict[str, Any]) -> ListObject[Any]:
        return client.billing.credit_balance_transactions.list(
            params=cast(Any, {**params, "credit_grant": credit_grant})
        )

    return _list


def _credit_grant_has_customer(credit_grant: dict[str, Any]) -> bool:
    """Credit grants issued to an Account rather than a Customer carry `customer_account` instead of
    `customer`. The summary endpoint takes one or the other, and we scope on `customer`, so skip the
    rest rather than sending a request Stripe would reject."""
    return bool(credit_grant.get("customer"))


def _customer_might_have_balance_transactions(customer: dict[str, Any]) -> bool:
    """Skip the per-customer balance-transactions call when the customer's credit balance is exactly 0.

    A customer balance transaction is a credit/debit against the customer's stored balance, so any
    customer that has ever had one and not netted it back to zero carries a non-zero ``balance``. The
    vast majority of customers never touch their balance, so this turns the full per-customer sweep
    (one call each, almost all empty) into a handful of calls.

    Tradeoff: a customer whose balance was credited and then fully consumed back to 0 has ledger
    entries but a 0 balance, so we won't fetch their history. The `balance_history_all_customers`
    source setting turns this skip off for accounts where that history matters. A missing ``balance``
    (unexpected payload shape) is treated as "might have" so we never silently drop data."""
    balance = customer.get("balance")
    return balance is None or balance != 0


def _customer_might_have_payment_methods(customer: dict[str, Any]) -> bool:
    """Skip the per-customer payment-methods call only when Stripe says the customer has none.

    Stripe documents `has_payment_method=false` as exact: `/v1/customers/:id/payment_methods` is then
    empty. `true` only means "likely", and Stripe can force it to `true` while it fixes a problem, so
    `true` always gets the call. The field is missing when the expand was not sent or Stripe refused
    it, and a missing field also gets the call, so no payment method is ever dropped."""
    return customer.get(CUSTOMER_HAS_PAYMENT_METHOD_FIELD) is not False


def _is_gated_expand_refused(error: stripe_lib.InvalidRequestError, field: str) -> bool:
    """True when Stripe rejects the request because of the gated expand.

    For an account without access, Stripe returns a 400 `invalid_request_error` with the message
    "This property cannot be included (data.<field>)" and no `code` or `param`. The match is on the
    field name in the `param` or the message, so a later machine-readable `param`, or a different
    message when Stripe retires the field, also falls back instead of failing the sync."""
    message = error.user_message or str(error)
    return field in (error.param or "") or field in message


def _list_parents_with_gated_expand(
    list_parents: Callable[..., ListObject[Any]],
    params: dict[str, Any],
    field: str,
    parent_id: str,
    logger: FilteringBoundLogger,
) -> Iterator[dict[str, Any]]:
    """List the parents with `expand[]=data.<field>`, and without it after Stripe refuses it.

    Stripe can remove an account's access at any time, so the refusal can come on any page, not only
    the first. The second listing continues after the last parent already handed over, so no parent is
    lost or swept twice. Stripe alerts on spikes of 400s, so one refusal stops the expand for the rest
    of the sweep."""
    last_parent_id: Optional[str] = None
    try:
        for obj in _call_stripe(list_parents, params={**params, "expand[]": f"data.{field}"}).auto_paging_iter():
            last_parent_id = obj[parent_id]
            yield obj
        return
    except stripe_lib.InvalidRequestError as e:
        if not _is_gated_expand_refused(e, field):
            raise
        logger.info(
            "Stripe: account refused the gated expand, listing parents without it",
            field=field,
            after_parent=last_parent_id,
        )
    resume_params = {"starting_after": last_parent_id} if last_parent_id is not None else {}
    yield from _call_stripe(list_parents, params={**params, **resume_params}).auto_paging_iter()


def _payment_method_history_snapshot_row(row: dict[str, Any]) -> dict[str, Any]:
    """Stamp observation metadata onto one payment-method row from the history seed sweep.

    The sweep can only observe currently-attached payment methods, so each row is a "snapshot"
    observation keyed by payment method + customer: re-running the sweep (e.g. the poll fallback
    while the webhook handler is disabled) refreshes the same row instead of appending a
    duplicate, and a payment method later attached to a different customer gets a distinct
    snapshot row rather than overwriting the first customer's history.
    """
    return {
        **row,
        HISTORY_EVENT_ID_COLUMN: f"{HISTORY_SNAPSHOT_EVENT_TYPE}:{row.get('id')}:{row.get('customer')}",
        HISTORY_EVENT_TYPE_COLUMN: HISTORY_SNAPSHOT_EVENT_TYPE,
        HISTORY_CAPTURED_AT_COLUMN: int(time.time()),
    }


@frozen
class StripeResumeConfig:
    """Where a sweep stopped, in whichever coordinate system it was walking.

    `starting_after` is a Stripe list cursor and only means anything against Stripe's own
    ordering, so it cannot carry over to a warehouse parent scan (and vice versa). The
    warehouse fields are the `ScanPosition` triple; a run that finds the wrong kind of state,
    or state from another table, version or filter, discards it and starts the sweep over.
    """

    starting_after: str | None = None
    nested_parent_id: str | None = None
    nested_starting_after: str | None = None
    warehouse_fragment_index: int | None = None
    warehouse_row_offset: int | None = None
    warehouse_table_uri: str | None = None
    warehouse_version: int | None = None
    # The parent's Delta table id. A reset purges and rebuilds the table at the same URI with
    # versions from 0, so the URI and version alone can name a different table.
    warehouse_table_id: str | None = None


def _scrub_client_secrets(obj: Any) -> Any:
    """Recursively strip Stripe ``client_secret`` values before an object is persisted to a warehouse table.

    PaymentIntent, SetupIntent, and embedded/custom Checkout Session objects carry a ``client_secret``
    that authorizes Stripe's client-side API to retrieve or confirm that specific payment or setup flow.
    Stripe requires it never be stored, logged, or exposed to anyone but the customer it belongs to, so
    persisting it into a queryable table would let anyone with warehouse access act on another customer's
    flow. Event objects embed full copies of these resources under ``data.object`` and
    ``data.previous_attributes``, so the walk descends into every nested mapping and list rather than only
    checking the top level.

    Returns scrubbed plain ``dict``/``list`` structures (scalars pass through unchanged). ``StripeObject``
    is a ``dict`` subclass, so nested SDK objects flatten into plain dicts, which the batcher already
    serializes the same way it handles the nested-resource dicts.
    """
    if isinstance(obj, Mapping):
        return {key: _scrub_client_secrets(value) for key, value in obj.items() if key != "client_secret"}
    if isinstance(obj, list):
        return [_scrub_client_secrets(value) for value in obj]
    return obj


class _WarehouseParentRows:
    """Parent rows streamed from the parent schema's Delta table, tracking where it is.

    Iterating yields the same plain dicts the Stripe listing yields, so the sweep body is
    identical on both paths. `position_after_current` is the coordinate to resume from once
    the row just yielded is finished with — the warehouse analogue of `starting_after`.
    `position_at_current` points at that row instead, for re-entering a parent whose own
    pages were only half read.
    """

    def __init__(
        self,
        table: "ParentTableRef",
        columns: list[str],
        page_size: int,
        schema_name: str,
        parent_name: str,
        start_position: Optional["ScanPosition"],
        resumable_source_manager: ResumableSourceManager[StripeResumeConfig],
        table_id: Optional[str] = None,
    ) -> None:
        self._table = table
        self.table_id = table_id
        self._resumable_source_manager = resumable_source_manager
        self._columns = columns
        self._parent_name = parent_name
        self._page_size = page_size
        self._schema_name = schema_name
        self._start_position = start_position
        self.position_at_current: Optional[ScanPosition] = None
        self.position_after_current: Optional[ScanPosition] = None

    def __iter__(self) -> Iterator[dict[str, Any]]:
        # noqa reason: keeps deltalake/pyarrow off the import path of the Stripe module — the
        # reader stack loads only when a warehouse-parent sweep actually runs.
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.warehouse_parent import (  # noqa: PLC0415
            WarehouseParentSnapshotFileMissingError,
            iter_parent_pages_with_positions,
        )

        try:
            for page in iter_parent_pages_with_positions(
                table=self._table,
                parent_name=self._parent_name,
                columns=self._columns,
                page_size=self._page_size,
                schema_name=self._schema_name,
                start_position=self._start_position,
            ):
                for index, row in enumerate(page.rows):
                    self.position_at_current = page.position_at(index, table=self._table)
                    self.position_after_current = page.position_after(index, table=self._table)
                    yield row
        except WarehouseParentSnapshotFileMissingError:
            # Every stored position names the pinned version, and `_reconcile_warehouse_resume`
            # pins a retry back to that version, so the retry would hit the same missing file.
            # Without state, the retry pins the current version and overwrites the table.
            self._resumable_source_manager.clear_state()
            raise


def _fixed_state(position: StripeResumeConfig) -> Callable[[pa.Table], StripeResumeConfig]:
    return lambda _table: position


def _flush_staging_state(
    batcher: Batcher,
    resumable_source_manager: ResumableSourceManager[StripeResumeConfig],
    state_for: Callable[[pa.Table], StripeResumeConfig],
) -> Iterator[pa.Table]:
    """Drain the batcher, staging a cursor only before the last table.

    A drained table can be one slice of an oversized chunk, and a cursor read off an earlier slice
    can end inside a parent whose rows continue in the next one. Only the last table's cursor
    covers every drained row, so only that one is staged, for the commit after its write.
    """
    while batcher.should_yield(include_incomplete_chunk=True):
        table = batcher.get_table()
        if not batcher.should_yield(include_incomplete_chunk=True):
            resumable_source_manager.save_state(state_for(table))
        yield table


def _resume_state(
    position: Optional["ScanPosition"], parent_id: Optional[str], parent_pages: Optional[_WarehouseParentRows] = None
) -> StripeResumeConfig:
    """Resume state in whichever coordinate system this sweep is walking."""
    if position is not None:
        return StripeResumeConfig(
            warehouse_fragment_index=position.fragment_index,
            warehouse_row_offset=position.row_offset,
            warehouse_table_uri=position.table_uri,
            warehouse_version=position.version,
            warehouse_table_id=parent_pages.table_id if parent_pages else None,
        )
    return StripeResumeConfig(starting_after=parent_id)


def _nested_checkpoint(
    py_table: pa.Table,
    parent_param: str,
    in_flight_parent: str,
    parent_pages: Optional["_WarehouseParentRows"],
    last_finished_parent: Optional[str],
) -> Optional[StripeResumeConfig]:
    """Where to restart after yielding `py_table`, or None when this chunk cannot name a position.

    A chunk that ends inside the parent still being paginated has to re-enter that parent. Skipping
    an unfinished parent drops the rest of its rows for good, while re-entering one that turns out
    to be exhausted costs a single empty call.
    """
    chunk_parent = py_table.column(parent_param)[-1].as_py()
    if chunk_parent != in_flight_parent:
        # Only a split batch ends a chunk on an earlier parent, whose position is no longer to
        # hand. Leave the previous checkpoint alone rather than claim progress past rows this
        # drain has not yielded yet.
        return None
    if "id" not in py_table.column_names:
        # Without an id there is no cursor into the parent's own pages, so the sweep can only move
        # past it. The one resource in this shape returns a single row per parent, which is
        # therefore finished by the time that row is written.
        return _resume_state(parent_pages.position_after_current if parent_pages else None, chunk_parent, parent_pages)
    return dataclasses.replace(
        _resume_state(parent_pages.position_at_current if parent_pages else None, last_finished_parent, parent_pages),
        nested_parent_id=chunk_parent,
        nested_starting_after=py_table.column("id")[-1].as_py(),
    )


def _trusted_nested_resume(
    resume_config: Optional[StripeResumeConfig],
    warehouse_start: Optional["ScanPosition"],
    from_warehouse: bool,
) -> Optional[StripeResumeConfig]:
    """`resume_config` when its nested cursor can still be trusted, else None.

    A nested cursor only means anything beside the parent cursor it was saved with. Whenever that
    parent cursor is discarded — state from the other coordinate system, or from another table or
    version — the sweep restarts from the first parent, and a cursor into some parent's pages
    would then skip rows this run has not written.
    """
    if resume_config is None or resume_config.nested_parent_id is None:
        return None
    if from_warehouse:
        return resume_config if warehouse_start is not None else None
    return resume_config if resume_config.warehouse_fragment_index is None else None


def _warehouse_start_position(
    resume_config: Optional[StripeResumeConfig], table: "ParentTableRef"
) -> Optional["ScanPosition"]:
    """A stored warehouse position, if it is still safe to resume from.

    Discards state saved against another table, version or coordinate system — including
    `starting_after` cursors from a run that took the API path, which name a place in Stripe's
    ordering and mean nothing here. A discarded position restarts the sweep rather than
    resuming somewhere arbitrary. `_reconcile_warehouse_resume` drops such state before the
    pipeline reads it, so that restart overwrites the table instead of appending to it.
    """
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.warehouse_parent import (  # noqa: PLC0415
        ScanPosition,
    )

    if resume_config is None or resume_config.warehouse_fragment_index is None:
        return None
    if resume_config.warehouse_row_offset is None or resume_config.warehouse_table_uri is None:
        return None
    if resume_config.warehouse_version is None:
        return None
    position = ScanPosition(
        fragment_index=resume_config.warehouse_fragment_index,
        row_offset=resume_config.warehouse_row_offset,
        table_uri=resume_config.warehouse_table_uri,
        version=resume_config.warehouse_version,
    )
    return position if position.matches(table, None) else None


def _batch_and_yield(objects: Any, batcher: Batcher):
    """Batch raw Stripe objects into pa.Tables and yield them. Yielding in small batches lets the
    pipeline write and persist the incremental watermark frequently, so progress survives a
    heartbeat timeout or redeploy."""
    for obj in objects:
        batcher.batch(_scrub_client_secrets(obj))
        while batcher.should_yield():
            yield batcher.get_table()

    while batcher.should_yield(include_incomplete_chunk=True):
        yield batcher.get_table()


def _build_resources(
    client: StripeClient,
    logger: Optional[FilteringBoundLogger] = None,
    client_factory: Optional[ClientFactory] = None,
    include_zero_balance_customers: bool = False,
    v2_client: Optional[StripeClient] = None,
) -> dict[str, Union[StripeResource, StripeNestedResource]]:
    """Single source of truth for the resources we sync from Stripe and how they relate.

    Used by both get_rows (for the actual sync) and validate_credentials (for permission
    checks). Nested resources carry their parent on `.parent`, so callers can derive the
    nested→parent linkage without restating it elsewhere.

    `logger` and `client_factory` are only consumed by the invoice and credit note line expansion;
    pass None when the caller doesn't need it (e.g. validation, which just probes the list
    endpoint). The factory gives each of its worker threads a client of its own.

    `v2_client` carries the Stripe-Context account scoping the v2 money-management lists need
    (see `_stripe_v2_client`); callers that pass no account scoping at all (validation, the
    shape-only lookups) can omit it and fall back to `client`.
    """
    invoices = StripeResource(
        method=(
            (lambda params: InvoiceListWithAllLines(params, logger, client_factory=client_factory))  # type: ignore
            if logger is not None and client_factory is not None
            else client.invoices.list
        )
    )
    credit_notes = StripeResource(
        method=(
            (lambda params: CreditNoteListWithAllLines(params, logger, client_factory=client_factory))  # type: ignore
            if logger is not None and client_factory is not None
            else client.credit_notes.list
        )
    )
    return {
        ACCOUNT_RESOURCE_NAME: StripeResource(method=client.accounts.list),
        BALANCE_TRANSACTION_RESOURCE_NAME: StripeResource(method=client.balance_transactions.list),
        CHARGE_RESOURCE_NAME: StripeResource(method=client.charges.list),
        CUSTOMER_RESOURCE_NAME: StripeResource(method=client.customers.list),
        DISPUTE_RESOURCE_NAME: StripeResource(method=client.disputes.list),
        INVOICE_ITEM_RESOURCE_NAME: StripeResource(method=client.invoice_items.list),
        INVOICE_RESOURCE_NAME: invoices,
        PAYOUT_RESOURCE_NAME: StripeResource(method=client.payouts.list),
        PRICE_RESOURCE_NAME: StripeResource(method=client.prices.list, params={"expand[]": "data.tiers"}),
        PRODUCT_RESOURCE_NAME: StripeResource(method=client.products.list),
        REFUND_RESOURCE_NAME: StripeResource(method=client.refunds.list),
        SUBSCRIPTION_RESOURCE_NAME: StripeResource(
            method=client.subscriptions.list,
            params={
                "status": "all",
                # Smaller page than DEFAULT_LIMIT because the expansions below bloat each object; see
                # SUBSCRIPTION_PAGE_LIMIT. Overrides the default `limit` in the merged params.
                "limit": SUBSCRIPTION_PAGE_LIMIT,
                # Expand discount objects so coupon details (amount_off, percent_off, duration) are inline.
                # Without expansion Stripe returns only discount IDs, which prevents revenue projection.
                # Key must be "expand" (not "expand[]") for a list value: the SDK encodes it as
                # expand[0]=…&expand[1]=…, whereas "expand[]" + a list yields expand[][0]=… (doubled
                # brackets), which Stripe rejects with "Invalid string: {...}".
                "expand": ["data.discounts", "data.items.data.discounts"],
            },
        ),
        CREDIT_NOTE_RESOURCE_NAME: credit_notes,
        COUPON_RESOURCE_NAME: StripeResource(method=client.coupons.list),
        # The one nested resource that reads its parent from the warehouse. Its skip predicate
        # answers from the parent row itself, so a run is dominated by paging the customer
        # listing rather than by child calls — the shape where dropping the listing pays.
        CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME: StripeNestedResource(
            method=client.customers.balance_transactions.list,
            nested_parent_param="customer",
            parent_id="id",
            parent=StripeResource(method=client.customers.list),
            parent_name=CUSTOMER_RESOURCE_NAME,
            parent_has_nested=None if include_zero_balance_customers else _customer_might_have_balance_transactions,
        ),
        # Stays on the parent API: the skip signal is the gated `has_payment_method` expand, which
        # only a live customer listing returns. Stripe forbids storing it, so the synced Customer
        # table never carries it.
        CUSTOMER_PAYMENT_METHOD_RESOURCE_NAME: StripeNestedResource(
            method=client.customers.payment_methods.list,
            nested_parent_param="customer",
            parent_id="id",
            parent=StripeResource(method=client.customers.list),
            parent_name=CUSTOMER_RESOURCE_NAME,
            parent_has_nested=_customer_might_have_payment_methods,
            parent_gated_expand_field=CUSTOMER_HAS_PAYMENT_METHOD_FIELD,
        ),
        # Same sweep as CustomerPaymentMethod, used only to seed the history table on its initial
        # sync; from then on `payment_method.*` webhook events land one row per event. The sweep
        # cannot see payment methods detached before it ran — Stripe exposes no endpoint listing
        # detached payment methods — so history from before the source connected is unrecoverable.
        CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME: StripeNestedResource(
            method=client.customers.payment_methods.list,
            nested_parent_param="customer",
            parent_id="id",
            parent=StripeResource(method=client.customers.list),
            parent_name=CUSTOMER_RESOURCE_NAME,
            parent_has_nested=_customer_might_have_payment_methods,
            parent_gated_expand_field=CUSTOMER_HAS_PAYMENT_METHOD_FIELD,
            row_transform=_payment_method_history_snapshot_row,
        ),
        PAYMENT_INTENT_RESOURCE_NAME: StripeResource(method=client.payment_intents.list),
        CHECKOUT_SESSION_RESOURCE_NAME: StripeResource(method=client.checkout.sessions.list),
        SUBSCRIPTION_SCHEDULE_RESOURCE_NAME: StripeResource(method=client.subscription_schedules.list),
        PROMOTION_CODE_RESOURCE_NAME: StripeResource(method=client.promotion_codes.list),
        # Tiers are only returned when expanded, same as Price. Key must be "expand[]" for a single
        # string value (see the Subscription note above for the list-valued form).
        PLAN_RESOURCE_NAME: StripeResource(method=client.plans.list, params={"expand[]": "data.tiers"}),
        TAX_RATE_RESOURCE_NAME: StripeResource(method=client.tax_rates.list),
        # `/v1/tax_ids` without an `owner` filter lists the account's own tax IDs. Customer-owned tax
        # IDs live under the customer and are not part of this list.
        TAX_ID_RESOURCE_NAME: StripeResource(method=client.tax_ids.list),
        QUOTE_RESOURCE_NAME: StripeResource(method=client.quotes.list),
        EVENT_RESOURCE_NAME: StripeResource(method=client.events.list),
        BILLING_METER_RESOURCE_NAME: StripeResource(method=client.billing.meters.list),
        BILLING_CREDIT_GRANT_RESOURCE_NAME: StripeResource(method=client.billing.credit_grants.list),
        # Stays on the parent API: the credit-grant listing fits in one page, so there is
        # no listing cost to remove.
        BILLING_CREDIT_BALANCE_TRANSACTION_RESOURCE_NAME: StripeNestedResource(
            method=_credit_balance_transaction_lister(client),
            nested_parent_param="credit_grant",
            parent_id="id",
            parent=StripeResource(method=client.billing.credit_grants.list),
            parent_name=BILLING_CREDIT_GRANT_RESOURCE_NAME,
            parent_has_nested=_credit_grant_has_customer,
            nested_params_from_parent=_credit_grant_customer_params,
        ),
        ENTITLEMENTS_FEATURE_RESOURCE_NAME: StripeResource(method=client.entitlements.features.list),
        INVOICE_PAYMENT_RESOURCE_NAME: StripeResource(method=client.invoice_payments.list),
        SETUP_INTENT_RESOURCE_NAME: StripeResource(method=client.setup_intents.list),
        PAYMENT_LINK_RESOURCE_NAME: StripeResource(method=client.payment_links.list),
        TRANSFER_RESOURCE_NAME: StripeResource(method=client.transfers.list),
        APPLICATION_FEE_RESOURCE_NAME: StripeResource(method=client.application_fees.list),
        TOPUP_RESOURCE_NAME: StripeResource(method=client.topups.list),
        REVIEW_RESOURCE_NAME: StripeResource(method=client.reviews.list),
        EARLY_FRAUD_WARNING_RESOURCE_NAME: StripeResource(method=client.radar.early_fraud_warnings.list),
        SHIPPING_RATE_RESOURCE_NAME: StripeResource(method=client.shipping_rates.list),
        # `/v1/subscription_items` requires a `subscription`, so it fans out over subscriptions. The
        # parent list skips the discount expansions the Subscription table uses — we only need ids.
        # Stays on the parent API: one call per subscription, no skip signal, so the listing is a small fraction of the run.
        SUBSCRIPTION_ITEM_RESOURCE_NAME: StripeNestedResource(
            method=client.subscription_items.list,
            nested_parent_param="subscription",
            parent_id="id",
            parent=StripeResource(method=client.subscriptions.list, params={"status": "all"}),
            parent_name=SUBSCRIPTION_RESOURCE_NAME,
        ),
        # `/v1/entitlements/active_entitlements` requires a `customer`.
        # Stays on the parent API: one call per customer, no skip signal, so the listing is a small fraction of the run.
        ENTITLEMENTS_ACTIVE_ENTITLEMENT_RESOURCE_NAME: StripeNestedResource(
            method=client.entitlements.active_entitlements.list,
            nested_parent_param="customer",
            parent_id="id",
            parent=StripeResource(method=client.customers.list),
            parent_name=CUSTOMER_RESOURCE_NAME,
        ),
        # Stays on the parent API: the credit-grant listing fits in one page, so there is
        # no listing cost to remove.
        BILLING_CREDIT_BALANCE_SUMMARY_RESOURCE_NAME: StripeNestedResource(
            method=_credit_balance_summary_lister(client),
            nested_parent_param="credit_grant",
            parent_id="id",
            parent=StripeResource(method=client.billing.credit_grants.list),
            parent_name=BILLING_CREDIT_GRANT_RESOURCE_NAME,
            parent_has_nested=_credit_grant_has_customer,
            nested_params_from_parent=_credit_grant_customer_params,
        ),
        # `/v1/setup_attempts` requires a `setup_intent`.
        # Stays on the parent API: one call per setup intent, no skip signal, so the listing is a small fraction of the run.
        SETUP_ATTEMPT_RESOURCE_NAME: StripeNestedResource(
            method=client.setup_attempts.list,
            nested_parent_param="setup_intent",
            parent_id="id",
            parent=StripeResource(method=client.setup_intents.list),
            parent_name=SETUP_INTENT_RESOURCE_NAME,
        ),
        # The invoice and credit note listings already fetch every line, so the line item tables read
        # the lines off each parent and spend no request per parent. A parent without lines costs nothing.
        INVOICE_LINE_ITEM_RESOURCE_NAME: StripeNestedResource(
            method=client.invoices.line_items.list,
            nested_parent_param="invoice",
            parent_id="id",
            parent=invoices,
            parent_name=INVOICE_RESOURCE_NAME,
            nested_from_parent=_embedded_lines,
        ),
        CREDIT_NOTE_LINE_ITEM_RESOURCE_NAME: StripeNestedResource(
            method=client.credit_notes.line_items.list,
            nested_parent_param="credit_note",
            parent_id="id",
            parent=credit_notes,
            parent_name=CREDIT_NOTE_RESOURCE_NAME,
            nested_from_parent=_embedded_lines,
        ),
        **{name: StripeResource(method=_v2_lister(v2_client or client, path)) for name, path in V2_LIST_PATHS.items()},
    }


def _client_factory(
    api_key: str, account_id: Optional[str], api_version: str
) -> Callable[[Optional[RateLimitCallback]], StripeClient]:
    def new_client(on_rate_limited: Optional[RateLimitCallback]) -> StripeClient:
        return _stripe_client(api_key, account_id, api_version, _tracked_stripe_http_client(on_rate_limited))

    return new_client


def _refetch_client_factory(api_key: str, account_id: Optional[str], api_version: str) -> PacedClientFactory:
    def new_client(on_rate_limited: RateLimitCallback, before_request: Callable[[], None]) -> StripeClient:
        http_client = _tracked_stripe_http_client(on_rate_limited, before_request=before_request, expects_lists=False)
        return _stripe_client(api_key, account_id, api_version, http_client)

    return new_client


def _stripe_client(
    api_key: str, account_id: Optional[str], api_version: str, http_client: RequestsClient
) -> StripeClient:
    return StripeClient(
        api_key,
        stripe_account=account_id,
        stripe_version=api_version,
        max_network_retries=2,
        base_addresses=_stripe_base_addresses(),
        http_client=http_client,
    )


def _stripe_v2_client(
    api_key: str, account_id: Optional[str], api_version: str, http_client: RequestsClient
) -> StripeClient:
    # Stripe's v2 APIs scope a request to a connected account with the Stripe-Context header, a
    # separate mechanism from v1's Stripe-Account that v2 does not recognize.
    return StripeClient(
        api_key,
        stripe_context=account_id,
        stripe_version=api_version,
        max_network_retries=2,
        base_addresses=_stripe_base_addresses(),
        http_client=http_client,
    )


def _lists_every_object(
    resource: Union[StripeResource, StripeNestedResource],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
    db_incremental_field_earliest_value: Optional[Any],
) -> bool:
    """Whether a read lists every object, or only the objects created after the stored cursor."""
    return (
        not should_use_incremental_field
        or (db_incremental_field_last_value is None and db_incremental_field_earliest_value is None)
        or isinstance(resource, StripeNestedResource)
    )


def _webhook_fallback(
    api_key: str,
    endpoint: str,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
    db_incremental_field_earliest_value: Optional[Any],
) -> Optional[WebhookFallback]:
    """How `get_rows` reads a webhook-sync table whose webhook is missing, or None when it reads nothing."""
    if endpoint in V2_LIST_PATHS:
        return WebhookFallback.FULL_REFRESH
    # Only the kind of resource matters here. Building the resources sends no request.
    resource = _build_resources(StripeClient(api_key)).get(endpoint)
    if resource is None:
        return None
    if _lists_every_object(
        resource, should_use_incremental_field, db_incremental_field_last_value, db_incremental_field_earliest_value
    ):
        return WebhookFallback.FULL_REFRESH
    return WebhookFallback.INCREMENTAL


def _parent_gated_expand_field(api_key: str, endpoint: str) -> Optional[str]:
    # Only the kind of resource matters here. Building the resources sends no request.
    resource = _build_resources(StripeClient(api_key)).get(endpoint)
    return resource.parent_gated_expand_field if isinstance(resource, StripeNestedResource) else None


def get_rows(
    api_key: str,
    endpoint: str,
    account_id: Optional[str],
    db_incremental_field_last_value: Optional[Any],
    db_incremental_field_earliest_value: Optional[Any],
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[StripeResumeConfig],
    api_version: str,
    should_use_incremental_field: bool = False,
    warehouse_parent: Optional["ParentTableRef"] = None,
    include_zero_balance_customers: bool = False,
    warehouse_table_id: Optional[str] = None,
    use_parent_gated_expand: bool = False,
    on_stopped_early: Optional[Callable[[], None]] = None,
    settle_listings: bool = False,
) -> Iterator[pa.Table]:
    new_client = _client_factory(api_key, account_id, api_version)
    client = new_client(None)
    v2_client = _stripe_v2_client(api_key, account_id, api_version, _tracked_stripe_http_client())
    default_params = {"limit": DEFAULT_LIMIT}
    resources = _build_resources(
        client,
        logger=logger,
        client_factory=new_client,
        include_zero_balance_customers=include_zero_balance_customers,
        v2_client=v2_client,
    )

    batcher = Batcher(logger=logger, chunk_size=STRIPE_CHUNK_SIZE)

    if endpoint in WEBHOOK_ONLY_ENDPOINTS:
        # Webhook-only resources (e.g. Discount) have no Stripe list endpoint — Discount
        # can only be retrieved in the context of a customer/subscription/invoice. These
        # tables are populated exclusively by their corresponding webhook events. Yield
        # nothing so the initial "sync" completes immediately, allowing the webhook source
        # manager to take over (it requires schema.initial_sync_complete=True before activating).
        logger.debug(f"Stripe: {endpoint} endpoint is webhook-only, skipping API list")
        return

    if endpoint in V2_LIST_PATHS and api_version not in STRIPE_V2_MONEY_MANAGEMENT_VERSIONS:
        raise StripeUnsupportedVersionError(endpoint, api_version)

    resource = resources.get(endpoint, None)
    if not resource:
        raise Exception(f"Stripe endpoint does not exist: {endpoint}")

    if endpoint in V2_LIST_PATHS:
        # A v2 page token cannot be saved as a v1 `starting_after` cursor, so these full-refresh tables
        # save no resume state. An interrupted sync reads the list again and overwrites the table.
        yield from _batch_and_yield(
            _iter_cleaning_errors(
                _call_stripe(resource.method, params={"limit": V2_LIST_PAGE_LIMIT}).auto_paging_iter()
            ),
            batcher,
        )
        return

    logger.debug(f"Stripe: reading from resource {resource}")

    incremental_field_config = APPEND_ONLY_INCREMENTAL_FIELDS.get(endpoint, [])
    incremental_field_name = incremental_field_config[0]["field"] if incremental_field_config else "created"
    # Only an append poll needs the bound (see `stripe_source`), and only these endpoints take a `created` filter.
    settled_params: dict[str, Any] = (
        {"created[lte]": int(time.time()) - INCREMENTAL_SETTLE_SECONDS}
        if settle_listings and incremental_field_config
        else {}
    )

    resume_config = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None

    # The isinstance check repeats one inside `_lists_every_object` so the type checker narrows
    # `resource` to a flat resource on the incremental path below.
    if isinstance(resource, StripeNestedResource) or _lists_every_object(
        resource, should_use_incremental_field, db_incremental_field_last_value, db_incremental_field_earliest_value
    ):
        logger.debug(f"Stripe: iterating all objects from resource")
        # Set only on the nested warehouse path; the final flush below is shared with flat
        # resources, which have no parent sweep to checkpoint.
        parent_pages: Optional[_WarehouseParentRows] = None
        resume_params = {}
        if resume_config is not None and resume_config.starting_after is not None:
            resume_params = {"starting_after": resume_config.starting_after}
            logger.debug(f"Stripe: resuming from object id: {resume_config.starting_after}")

        if isinstance(resource, StripeNestedResource):
            # Reading the parent from its synced table replaces the whole paged listing with
            # one filtered scan. Everything downstream — the skip predicate, the child call,
            # the 404 skip, the row stamping — is untouched: only where parent rows come from
            # changes, and an unresolved table leaves this on the API path exactly as before.
            parent_rows: Iterable[dict[str, Any]]
            warehouse_start = (
                _warehouse_start_position(resume_config, warehouse_parent) if warehouse_parent is not None else None
            )
            if warehouse_parent is not None:
                converted = WAREHOUSE_PARENT_FANOUT[endpoint]
                parent_pages = _WarehouseParentRows(
                    table=warehouse_parent,
                    columns=[resource.parent_id, *converted.extra_columns],
                    page_size=DEFAULT_LIMIT,
                    schema_name=endpoint,
                    parent_name=converted.schema,
                    start_position=warehouse_start,
                    resumable_source_manager=resumable_source_manager,
                    table_id=warehouse_table_id,
                )
                parent_rows = parent_pages
            elif use_parent_gated_expand and resource.parent_gated_expand_field is not None:
                parent_rows = _list_parents_with_gated_expand(
                    resource.parent.method,
                    params={**default_params, **resource.parent.params, **resume_params},
                    field=resource.parent_gated_expand_field,
                    parent_id=resource.parent_id,
                    logger=logger,
                )
            else:
                parent_rows = _call_stripe(
                    resource.parent.method,
                    params={**default_params, **resource.parent.params, **resume_params},
                ).auto_paging_iter()
            # Path-scoped services (e.g. customers.payment_methods.list) take the parent id as a
            # method keyword, while flat services with a required filter (e.g.
            # entitlements.active_entitlements.list) accept it only inside `params`. Route by the
            # method's actual signature so both shapes get the parent id where Stripe expects it.
            parent_param_is_kwarg = resource.nested_parent_param in inspect.signature(resource.method).parameters
            skipped_parents = 0
            parents_consumed = 0
            parents_since_checkpoint = 0
            last_checkpoint_at = time.monotonic()
            # Seeded from where this run started, so an interruption before any parent finishes
            # checkpoints there rather than back at the first parent.
            last_finished_parent: Optional[str] = resume_config.starting_after if resume_config else None
            last_finished_position: Optional[ScanPosition] = warehouse_start
            nested_resume = _trusted_nested_resume(
                resume_config, warehouse_start, from_warehouse=warehouse_parent is not None
            )
            sweep_resumed = bool(resume_params) or warehouse_start is not None

            # Counts every parent row the listing handed over, including the ones
            # `parent_has_nested` ruled out, so that the number means the same thing on both
            # parent sources. Reported at every checkpoint and not only after the loop, because
            # the pipeline raises `WorkerShuttingDownError` inside this loop for a resumable
            # source: a line emitted only after the loop would be lost on every deploy that lands
            # mid-sweep, which is when the longest sweeps are running.
            def report_parent_rows_consumed() -> None:
                log_fanout_parent_rows_consumed(
                    logger,
                    parent_source="warehouse" if warehouse_parent is not None else "api",
                    rows_total=parents_consumed,
                    resumed=sweep_resumed,
                )

            for obj in parent_rows:
                # Checkpoint the sweep's position through the parent list every so often. The only
                # other checkpoint fires when a chunk fills, which for a sparse nested resource
                # (most customers have no payment methods) can take the entire customer base — so a
                # sweep could walk hundreds of thousands of parents, one API call each, without ever
                # recording progress, and a pod death restarted it from the first parent forever.
                # Every buffered row belongs to a parent at or before `last_finished_parent`, so the
                # position is staged right before the last table of the flush and the pipeline commits
                # it once that table is written. With nothing buffered there is nothing to wait for,
                # and a sparse sweep that never writes a row would otherwise never record progress.
                checkpoint_due = (
                    parents_since_checkpoint >= NESTED_SWEEP_CHECKPOINT_PARENTS
                    or time.monotonic() - last_checkpoint_at >= NESTED_SWEEP_CHECKPOINT_SECONDS
                )
                if checkpoint_due and last_finished_parent is not None:
                    position = _resume_state(last_finished_position, last_finished_parent, parent_pages)
                    if batcher.should_yield(include_incomplete_chunk=True):
                        yield from _flush_staging_state(batcher, resumable_source_manager, _fixed_state(position))
                    else:
                        resumable_source_manager.save_state(position)
                        # Nothing is buffered in the source, so this is where a sparse sweep can hand
                        # off. The pipeline still guards the commit until no queue row is held.
                        resumable_source_manager.safe_point()
                    parents_since_checkpoint = 0
                    last_checkpoint_at = time.monotonic()
                    report_parent_rows_consumed()

                parent_obj_id = obj[resource.parent_id]
                parents_consumed += 1
                parents_since_checkpoint += 1
                nested_resume_params: dict[str, Any] = {}
                if nested_resume is not None and parent_obj_id == nested_resume.nested_parent_id:
                    nested_resume_params = {"starting_after": nested_resume.nested_starting_after}
                    nested_resume = None
                # Skip parents that a cheap signal on the parent object rules out — avoids one empty
                # nested call per parent (the bulk of Stripe API volume for these resources).
                if resource.parent_has_nested is not None and not resource.parent_has_nested(obj):
                    skipped_parents += 1
                    last_finished_parent = parent_obj_id
                    last_finished_position = parent_pages.position_after_current if parent_pages else None
                    continue
                parent_params = resource.nested_params_from_parent(obj) if resource.nested_params_from_parent else {}
                nested_params = {**default_params, **resource.params, **parent_params, **nested_resume_params}
                nested_kwargs: dict[str, Any] = {}
                if parent_param_is_kwarg:
                    nested_kwargs[resource.nested_parent_param] = parent_obj_id
                else:
                    nested_params[resource.nested_parent_param] = parent_obj_id
                try:
                    nested_objects: Iterable[Any]
                    if resource.nested_from_parent is not None:
                        nested_objects = _objects_after(
                            resource.nested_from_parent(obj), nested_params.get("starting_after")
                        )
                    else:
                        nested_objects = _call_stripe(
                            resource.method,
                            params=nested_params,
                            **nested_kwargs,
                        ).auto_paging_iter()
                    for nested_obj in nested_objects:
                        row = {
                            **nested_obj,
                            **{resource.nested_parent_param: parent_obj_id},
                        }
                        if resource.row_transform is not None:
                            row = resource.row_transform(row)
                        batcher.batch(_scrub_client_secrets(row))

                        # A single batch can split into several ready chunks, so drain them all
                        # before batching the next item — otherwise the next batch() trips the
                        # "table already ready" guard.
                        while batcher.should_yield():
                            py_table = batcher.get_table()
                            checkpoint = _nested_checkpoint(
                                py_table,
                                resource.nested_parent_param,
                                parent_obj_id,
                                parent_pages,
                                last_finished_parent,
                            )
                            if checkpoint is not None:
                                resumable_source_manager.save_state(checkpoint)
                            yield py_table
                except stripe_lib.InvalidRequestError as e:
                    # The parent was deleted between listing it and fetching its nested resources,
                    # so Stripe 404s the nested call. Skip the now-gone parent and keep syncing the
                    # rest rather than failing the whole import.
                    if not _is_stripe_resource_missing_error(e):
                        raise
                    logger.debug(f"Stripe: skipping {resource.nested_parent_param}={parent_obj_id}, no longer exists")
                # Reached whether the nested call succeeded or the parent had vanished: either way
                # this parent contributes nothing further, so the sweep may resume after it.
                last_finished_parent = parent_obj_id
                last_finished_position = parent_pages.position_after_current if parent_pages else None
            report_parent_rows_consumed()
            if skipped_parents:
                logger.debug(
                    f"Stripe: skipped {skipped_parents} {resource.nested_parent_param}(s) with no nested data, saving that many API calls"
                )
        else:

            def _list_resource(params: dict[str, Any]) -> Any:
                return _iter_cleaning_errors(_call_stripe(resource.method, params=params).auto_paging_iter())

            base_list_params = {**default_params, **resource.params, **settled_params}
            list_params = {**base_list_params, **resume_params}
            cursor_restarted = False
            # Stripe lists newest first. These track the timestamp of the last object listed in this run
            # and the ids listed at that second, so a refused cursor can be replaced by a `created` bound.
            boundary_created: Optional[int] = None
            boundary_ids: set[str] = set()
            last_recovery: Optional[tuple[int, int]] = None
            while True:
                try:
                    for obj in _list_resource(list_params):
                        obj_created = obj.get(incremental_field_name)
                        if isinstance(obj_created, int):
                            if obj_created == boundary_created and obj["id"] in boundary_ids:
                                continue
                            if obj_created != boundary_created:
                                boundary_created, boundary_ids = obj_created, set()
                            boundary_ids.add(obj["id"])
                        batcher.batch(_scrub_client_secrets(obj))

                        while batcher.should_yield():
                            py_table = batcher.get_table()
                            # Staged before the yield, so the commit that follows this table's write covers it.
                            last_cur = py_table.column("id")[-1].as_py()
                            resumable_source_manager.save_state(StripeResumeConfig(starting_after=last_cur))
                            yield py_table
                    break
                except stripe_lib.InvalidRequestError as e:
                    # A cursor saved by a previous run, or the SDK's own `auto_paging_iter()` cursor
                    # mid-run (it resumes with `starting_after=<last listed item's id>`), can outlive
                    # the object it names, e.g. the invoice_payment it pointed at was deleted between
                    # the page that listed it and the next-page request. Stripe names the parameter it
                    # refused, so a 404 on any other parameter is a different failure. It also omits
                    # the parameter on some 404s, so an absent one is decided by the state below.
                    if not _is_stripe_resource_missing_error(e) or getattr(e, "param", None) not in (
                        None,
                        "starting_after",
                    ):
                        raise
                    if boundary_created is None:
                        # Nothing was listed yet, so the refused cursor came from a previous run: the
                        # object it names (e.g. a voided invoice_payment) is gone. Every retry would
                        # 404 the same way, so restart the listing once from the beginning.
                        if cursor_restarted or not resume_params:
                            raise
                        logger.debug(
                            f"Stripe: resume cursor {resume_params['starting_after']} no longer exists, restarting {endpoint} from the beginning"
                        )
                        resume_params = {}
                        cursor_restarted = True
                        list_params = base_list_params
                        continue
                    # The auto-paging cursor (the last object listed) was refused mid-run. Stripe can
                    # list an object and still refuse its id as `starting_after`, so a restart would
                    # reach the same page boundary. Continue from the last listed second with a
                    # `created` bound instead, and skip the objects already listed at that second.
                    # Raise when a recovery made no progress, so a refused cursor cannot loop forever.
                    recovery = (boundary_created, len(boundary_ids))
                    if not incremental_field_config or recovery == last_recovery:
                        raise
                    logger.debug(
                        f"Stripe: paging cursor for {endpoint} was refused, continuing from created <= {boundary_created}"
                    )
                    last_recovery = recovery
                    list_params = {**base_list_params, "created[lte]": boundary_created}

        def trailing_state(py_table: pa.Table) -> StripeResumeConfig:
            if isinstance(resource, StripeNestedResource):
                last_cur = py_table.column(resource.nested_parent_param)[-1].as_py()
            else:
                last_cur = py_table.column("id")[-1].as_py()
            return _resume_state(parent_pages.position_after_current if parent_pages else None, last_cur, parent_pages)

        yield from _flush_staging_state(batcher, resumable_source_manager, trailing_state)

        return

    # The run budget covers both listings, so the clock starts before the first one.
    incremental_started_at = time.monotonic()

    # check for any objects less than the minimum object we already have
    if db_incremental_field_earliest_value is not None:
        logger.debug(
            f"Stripe: iterating earliest objects from resource: created[lt] = {db_incremental_field_earliest_value}"
        )

        stripe_objects = _call_stripe(
            resource.method,
            params={
                **default_params,
                **resource.params,
                f"created[lt]": db_incremental_field_earliest_value,
            },
        )
        yield from _batch_and_yield(_iter_cleaning_errors(stripe_objects.auto_paging_iter()), batcher)

    # check for any objects more than the maximum object we already have
    if db_incremental_field_last_value is not None:
        logger.debug(f"Stripe: iterating latest objects from resource: created[gt] = {db_incremental_field_last_value}")

        watermark = _coerce_incremental_cursor(db_incremental_field_last_value)
        if watermark is None:
            stripe_objects = _call_stripe(
                resource.method,
                params={
                    **default_params,
                    **resource.params,
                    **settled_params,
                    f"created[gt]": db_incremental_field_last_value,
                },
            )
            yield from _batch_and_yield(_iter_cleaning_errors(stripe_objects.auto_paging_iter()), batcher)
            return

        # A watermark that a run without the bound saved can be newer than the bound. Nothing between
        # the two has settled yet, and Stripe does not document how it answers a reversed range.
        if settled_params and watermark >= settled_params["created[lte]"]:
            return

        latest_objects = _latest_objects_oldest_first(
            resource,
            # The anchor lookup replaces this `created[lte]` with the watermark.
            {**default_params, **resource.params, **settled_params},
            watermark,
            incremental_field_name,
            logger,
            started_at=incremental_started_at,
            on_stopped_early=on_stopped_early,
        )
        yield from _batch_and_yield(latest_objects, batcher)


def _latest_objects_oldest_first(
    resource: StripeResource,
    params: dict[str, Any],
    watermark: int,
    incremental_field_name: str,
    logger: FilteringBoundLogger,
    started_at: float,
    on_stopped_early: Optional[Callable[[], None]] = None,
) -> Iterator[Any]:
    """Yield the objects created after `watermark`, oldest first when they fill more than a page.

    Stripe lists newest first, and the watermark moves only when a run completes, so a newest-first
    read has no safe place to stop. `ending_before` the newest object at or before the watermark
    lists the newer objects oldest first. The newest value read is then always a safe watermark, so
    after `INCREMENTAL_RUN_SECONDS` the read stops between two values and the run completes.
    """

    def listing(extra_params: dict[str, Any]) -> Generator[Any]:
        return _iter_cleaning_errors(
            _call_stripe(resource.method, params={**params, **extra_params}).auto_paging_iter()
        )

    page_size = int(params.get("limit", DEFAULT_LIMIT))
    newest_first = listing({"created[gt]": watermark})
    first_page = list(itertools.islice(newest_first, page_size + 1))
    anchor = next(listing({"created[lte]": watermark, "limit": 1}), None) if len(first_page) > page_size else None
    if anchor is None:
        # Almost every sync reads one page. Without an object at or before the watermark, for example
        # after Stripe dropped its old events, nothing marks where an oldest-first read starts.
        objects: Iterator[Any] = itertools.chain(first_page, newest_first)
    else:
        newest_first.close()
        objects = listing({"ending_before": anchor["id"]})

    last_value: int | None = None
    for obj in objects:
        value: int = obj[incremental_field_name]
        # Some endpoints filter on `created` and track another field, so the watermark is checked again.
        if value <= watermark:
            continue
        # The read stops only between two values, because the next sync skips the objects at the last value.
        out_of_time = anchor is not None and time.monotonic() - started_at >= INCREMENTAL_RUN_SECONDS
        if out_of_time and last_value is not None and value != last_value:
            logger.warning(
                f"Stripe: this sync read objects created up to {datetime.fromtimestamp(last_value, tz=UTC).isoformat()}. "
                "The next sync continues from there."
            )
            if on_stopped_early is not None:
                on_stopped_early()
            return
        last_value = value
        yield obj


# How far an invoice is through its lifecycle. An uncollectible invoice can still be paid or voided.
_INVOICE_STATUS_STAGE = {"draft": 1, "open": 2, "uncollectible": 3, "paid": 4, "void": 4}


def _webhook_tie_break(obj: dict) -> int:
    if obj.get("object") != "invoice":
        return 0
    return _INVOICE_STATUS_STAGE.get(obj.get("status") or "", 0)


@frozen
class _LatestWebhookObjects:
    objects: list[dict[str, Any]]
    conflicted_ids: frozenset[str]


def _latest_webhook_objects_with_conflicts(table: pa.Table) -> _LatestWebhookObjects:
    data_col = table.column("data").to_pylist()
    created_col = table.column("created").to_pylist()

    # Deduplicate by object id, keeping the event with the latest created timestamp.
    # Multiple webhook events (e.g. customer.created then customer.updated) can reference
    # the same object, and delta merge doesn't deduplicate within the source batch.
    best_by_id: dict[str, tuple[tuple[int, int], dict]] = {}
    conflicted_ids: set[str] = set()
    for data_str, event_created in zip(data_col, created_col):
        if data_str is None:
            continue
        obj = orjson.loads(data_str)["object"]
        obj_id = obj.get("id")
        if obj_id is None:
            continue

        ts = event_created if isinstance(event_created, int) else 0
        # `created` is a whole second and one Stripe operation emits several events for an object
        # inside it. Stripe does not deliver those events in order, so on a tie the row order can
        # put a pre-payment snapshot after the payment event. The further invoice status wins the
        # tie, because an invoice does not move back to an earlier status.
        rank = (ts, _webhook_tie_break(obj))
        existing = best_by_id.get(obj_id)
        if existing is not None:
            if rank > existing[0]:
                conflicted_ids.discard(obj_id)
            elif rank == existing[0] and obj != existing[1]:
                conflicted_ids.add(obj_id)
        # Later rows win full ties as a fallback when the current object cannot be read.
        if existing is None or rank >= existing[0]:
            best_by_id[obj_id] = (rank, obj)

    return _LatestWebhookObjects(
        objects=[obj for _, obj in best_by_id.values()], conflicted_ids=frozenset(conflicted_ids)
    )


def _latest_webhook_objects(table: pa.Table) -> list[dict[str, Any]]:
    return _latest_webhook_objects_with_conflicts(table).objects


def _webhook_table_transformer(table: pa.Table) -> pa.Table:
    return table_from_py_list([_scrub_client_secrets(obj) for obj in _latest_webhook_objects(table)])


def _refetching_webhook_table_transformer(refetcher: WebhookObjectRefetcher) -> Callable[[pa.Table], pa.Table]:
    def transform(table: pa.Table) -> pa.Table:
        latest = _latest_webhook_objects_with_conflicts(table)
        objects = refetcher.complete(latest.objects, conflicted_ids=latest.conflicted_ids)
        return table_from_py_list([_scrub_client_secrets(obj) for obj in objects])

    return transform


def _webhook_event(staged: dict[str, Any]) -> WebhookEvent | None:
    data = staged.get("data")
    if not isinstance(data, str):
        return None
    obj = orjson.loads(data).get("object")
    if not isinstance(obj, dict) or obj.get("id") is None:
        return None
    created = staged.get("created")
    return WebhookEvent(
        row=_scrub_client_secrets(obj),
        event_id=staged.get("id"),
        time=datetime.fromtimestamp(created, UTC) if isinstance(created, int) else None,
        rank=_webhook_tie_break(obj),
    )


def webhook_events(endpoint: str) -> WebhookEvents | None:
    # The payment method history table already keeps one row per event.
    if endpoint == CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME:
        return None
    return WebhookEvents(read=_webhook_event)


def _lines_truncated(obj: dict[str, Any]) -> bool:
    lines = obj.get("lines")
    return isinstance(lines, Mapping) and bool(lines.get("has_more"))


def _tiers_missing(obj: dict[str, Any]) -> bool:
    return obj.get("billing_scheme") == "tiered" and not obj.get("tiers")


def _subscription_discounts(obj: Mapping[str, Any]) -> list[Any]:
    items = (obj.get("items") or {}).get("data") or []
    return [*(obj.get("discounts") or []), *(d for item in items for d in (item.get("discounts") or []))]


def _discounts_unexpanded(obj: dict[str, Any]) -> bool:
    return any(isinstance(discount, str) for discount in _subscription_discounts(obj))


def _with_all_lines(obj: dict[str, Any], lines: list[Any]) -> dict[str, Any]:
    return {**obj, "lines": {**obj["lines"], "data": lines, "has_more": False, "url": None}}


def _with_tiers(obj: dict[str, Any], fetched: Mapping[str, Any]) -> dict[str, Any]:
    return {**obj, "tiers": fetched.get("tiers")}


def _with_expanded_discounts(subscription: dict[str, Any], fetched: Mapping[str, Any]) -> dict[str, Any]:
    expanded = {
        discount["id"]: discount for discount in _subscription_discounts(fetched) if isinstance(discount, Mapping)
    }

    # An id the subscription no longer lists stays an id, so a later removal does not reach the event's state.
    def expand(discounts: list[Any]) -> list[Any]:
        return [expanded.get(d, d) if isinstance(d, str) else d for d in discounts]

    merged = {**subscription}
    if subscription.get("discounts"):
        merged["discounts"] = expand(subscription["discounts"])
    items = subscription.get("items")
    if isinstance(items, Mapping) and items.get("data"):
        merged["items"] = {
            **items,
            "data": [
                {**item, "discounts": expand(item["discounts"])} if item.get("discounts") else item
                for item in items["data"]
            ],
        }
    return merged


# Incomplete payloads keep their event fields because a current read could overwrite their past state.
# Conflicted snapshots use the current object because their event order cannot be recovered.
WEBHOOK_REFETCH: dict[str, WebhookRefetch] = {
    CUSTOMER_RESOURCE_NAME: WebhookRefetch(
        is_incomplete=lambda _customer: False,
        fetch_current=lambda client, customer: _scrub_client_secrets(client.customers.retrieve(customer["id"])),
    ),
    INVOICE_RESOURCE_NAME: WebhookRefetch(
        is_incomplete=_lines_truncated,
        fetch=lambda client, invoice: list(
            client.invoices.line_items.list(invoice["id"], params={"limit": DEFAULT_LIMIT}).auto_paging_iter()
        ),
        merge=_with_all_lines,
    ),
    CREDIT_NOTE_RESOURCE_NAME: WebhookRefetch(
        is_incomplete=_lines_truncated,
        fetch=lambda client, credit_note: list(
            client.credit_notes.line_items.list(credit_note["id"], params={"limit": DEFAULT_LIMIT}).auto_paging_iter()
        ),
        merge=_with_all_lines,
    ),
    PRICE_RESOURCE_NAME: WebhookRefetch(
        is_incomplete=_tiers_missing,
        fetch=lambda client, price: client.prices.retrieve(price["id"], params={"expand": ["tiers"]}),
        merge=_with_tiers,
    ),
    PLAN_RESOURCE_NAME: WebhookRefetch(
        is_incomplete=_tiers_missing,
        fetch=lambda client, plan: client.plans.retrieve(plan["id"], params={"expand": ["tiers"]}),
        merge=_with_tiers,
    ),
    SUBSCRIPTION_RESOURCE_NAME: WebhookRefetch(
        is_incomplete=_discounts_unexpanded,
        fetch=lambda client, subscription: client.subscriptions.retrieve(
            subscription["id"], params={"expand": ["discounts", "items.data.discounts"]}
        ),
        merge=_with_expanded_discounts,
    ),
}


def _webhook_history_table_transformer(table: pa.Table) -> pa.Table:
    """Turn a batch of webhook events into history rows: one immutable row per event.

    Unlike `_webhook_table_transformer` there is no latest-per-object collapse — several events
    for the same payment method in one batch (attached, updated, detached) must all survive, or
    the intermediate states the table exists to record are lost. Rows are keyed by the Stripe
    event id instead, so a redelivered event refreshes its own row rather than duplicating it.

    Reading columns through `_column` (None-filled when absent) keeps a malformed payload — only
    reachable with the signature check bypassed — from raising and wedging the batch forever:
    the S3 files are only deleted after the job completes, so a raising transformer would replay
    the same poison batch on every sync.
    """

    def _column(name: str) -> list[Any]:
        if name in table.column_names:
            return table.column(name).to_pylist()
        return [None] * table.num_rows

    rows: dict[str, dict] = {}
    for event_id, event_type, data_str, event_created in zip(
        _column("id"), _column("type"), _column("data"), _column("created")
    ):
        if event_id is None or data_str is None:
            continue
        data = _scrub_client_secrets(orjson.loads(data_str))
        obj = data.get("object")
        if not isinstance(obj, dict) or obj.get("id") is None:
            continue
        # `previous_attributes` carries the pre-event values of the fields the event changed —
        # for `payment_method.detached` that's the customer the method was detached from, which
        # the object itself no longer shows (its `customer` is null after detachment).
        previous_attributes = data.get("previous_attributes")
        rows[event_id] = {
            **obj,
            HISTORY_EVENT_ID_COLUMN: event_id,
            HISTORY_EVENT_TYPE_COLUMN: event_type,
            HISTORY_CAPTURED_AT_COLUMN: event_created if isinstance(event_created, int) else None,
            HISTORY_PREVIOUS_ATTRIBUTES_COLUMN: (
                orjson.dumps(previous_attributes).decode() if previous_attributes else None
            ),
        }

    return table_from_py_list(list(rows.values()))


def _resolve_warehouse_parent(
    endpoint: str,
    team_id: Optional[int],
    source_id: Optional[str],
    use_warehouse_parent: bool,
) -> Optional["ParentTableRef"]:
    """The parent's Delta table for this sweep, or None to page the parent endpoint instead.

    Resolved here rather than inside the sweep because this runs in sync source-build context:
    it reads the ORM, and the pipeline's iterator threads are the wrong place for ad-hoc DB
    connections. Resolving eagerly also pins the parent's version for the whole fan-out and
    validates the projected columns while falling back to the API is still possible.
    """
    if not use_warehouse_parent or endpoint not in WAREHOUSE_PARENT_FANOUT or team_id is None or not source_id:
        return None

    # noqa reason: keeps deltalake/pyarrow off the import path of every Stripe import.
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.warehouse_parent import (  # noqa: PLC0415
        try_resolve_parent_table,
    )

    converted = WAREHOUSE_PARENT_FANOUT[endpoint]
    return try_resolve_parent_table(
        team_id=team_id,
        source_id=source_id,
        parent_name=converted.schema,
        required_columns=["id", *converted.extra_columns],
        schema_name=endpoint,
    )


def _reconcile_warehouse_resume(
    endpoint: str,
    warehouse_parent: Optional["ParentTableRef"],
    resumable_source_manager: ResumableSourceManager[StripeResumeConfig],
    logger: FilteringBoundLogger,
) -> tuple[Optional["ParentTableRef"], Optional[str]]:
    """The parent table this attempt sweeps and its Delta table id, after making the stored resume
    state agree with them.

    The pipeline appends every batch of an attempt that finds resume state to what the earlier
    attempts wrote, and only an attempt that finds none overwrites the table. So a sweep that
    restarts from its first parent while the state is still there writes every row from before the
    interruption a second time, once per restart.

    The usual cause is the parent moving on: a webhook-synced Customer table commits every drain,
    so the next attempt resolves a newer version than its checkpoint names. That attempt is pinned
    back to the checkpointed version while it is still readable, so the position applies again.
    Any other state the sweep would discard — another or a rebuilt table, a version past the vacuum
    window, a cursor from the other parent path — is dropped here, at build time, before the
    pipeline checks for it, so the restart runs as a fresh attempt that overwrites the table.
    """
    if endpoint not in WAREHOUSE_PARENT_FANOUT:
        return warehouse_parent, None

    table_id: Optional[str] = None
    if warehouse_parent is not None:
        # noqa reason: keeps deltalake/pyarrow off the import path of every Stripe import.
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.warehouse_parent import (  # noqa: PLC0415
            parent_table_id,
            pin_parent_table_version,
        )

        table_id = parent_table_id(warehouse_parent)

    if not resumable_source_manager.can_resume():
        return warehouse_parent, table_id
    resume_config = resumable_source_manager.load_state()
    if resume_config is None:
        return warehouse_parent, table_id

    if warehouse_parent is None:
        if resume_config.warehouse_fragment_index is None:
            return None, None
    elif (
        table_id is not None
        and resume_config.warehouse_table_id == table_id
        and resume_config.warehouse_table_uri == warehouse_parent.uri
        and resume_config.warehouse_version is not None
    ):
        pinned = pin_parent_table_version(warehouse_parent, resume_config.warehouse_version)
        if pinned is not None and _warehouse_start_position(resume_config, pinned) is not None:
            logger.info(
                "Stripe: resuming the sweep on the parent version it checkpointed against",
                endpoint=endpoint,
                pinned_version=pinned.version,
                latest_version=warehouse_parent.version,
                fragment_index=resume_config.warehouse_fragment_index,
                row_offset=resume_config.warehouse_row_offset,
            )
            return pinned, table_id

    logger.info(
        "Stripe: dropping resume state the sweep cannot continue from, so this attempt rewrites the table",
        endpoint=endpoint,
        parent_source="warehouse" if warehouse_parent is not None else "api",
    )
    resumable_source_manager.clear_state()
    return warehouse_parent, table_id


def stripe_source(
    api_key: str | Callable[[], str],
    account_id: Optional[str],
    endpoint: str,
    db_incremental_field_last_value: Optional[Any],
    db_incremental_field_earliest_value: Optional[Any],
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[StripeResumeConfig],
    webhook_source_manager: WebhookSourceManager,
    api_version: str,
    should_use_incremental_field: bool = False,
    team_id: Optional[int] = None,
    source_id: Optional[str] = None,
    use_warehouse_parent: bool = False,
    api_key_provider: Optional[Callable[[], str]] = None,
    include_zero_balance_customers: bool = False,
    parent_gated_expand_enabled: Optional[Callable[[], bool]] = None,
    events: Optional[WebhookEvents] = None,
):
    # Only the endpoints with a PostHog-managed canonical schema have column hints; the rest let the
    # pipeline infer their columns from the rows Stripe returns.
    table_name = f"stripe_{endpoint.lower()}"
    column_mapping = get_dlt_mapping_for_external_table(table_name) if table_name in external_tables else {}
    column_hints = {key: value.get("data_type") for key, value in column_mapping.items()}

    # Get the incremental field name for partition keys
    incremental_field_config = APPEND_ONLY_INCREMENTAL_FIELDS.get(endpoint, [])
    incremental_field_name = incremental_field_config[0]["field"] if incremental_field_config else "created"

    # Webhook-only endpoints (e.g. Discount) have no list endpoint to poll, so the webhook is the
    # sole source of truth: activate webhook mode from the first sync and skip the reset wipe on
    # re-enable — a poll could never rebuild the table.
    webhook_only = endpoint in WEBHOOK_ONLY_ENDPOINTS
    webhook_enabled = async_to_sync(webhook_source_manager.webhook_enabled)(webhook_only=webhook_only)
    warehouse_parent = _resolve_warehouse_parent(endpoint, team_id, source_id, use_warehouse_parent)
    warehouse_table_id: Optional[str] = None

    # A callable key is resolved only when the run calls the Stripe API. A webhook run that reads
    # stored events keeps going while the OAuth connection needs a reconnect.
    def resolve_api_key() -> str:
        return api_key if isinstance(api_key, str) else api_key()

    polling_api_key = ""
    settle_listings = False
    if not webhook_enabled:
        polling_api_key = resolve_api_key()
        # A webhook table reads only webhook events after its initial sync, so an object that the
        # settle bound held back from that sync, created before the webhook existed, never arrives.
        settle_listings = should_use_incremental_field and not async_to_sync(webhook_source_manager.schema_is_webhook)()
        warehouse_parent, warehouse_table_id = _reconcile_warehouse_resume(
            endpoint, warehouse_parent, resumable_source_manager, logger
        )
        # A webhook-only endpoint has no list to poll, so its run reads nothing and has no fallback.
        if webhook_source_manager.webhook_missing and not webhook_only:
            fallback = _webhook_fallback(
                polling_api_key,
                endpoint,
                should_use_incremental_field,
                db_incremental_field_last_value,
                db_incremental_field_earliest_value,
            )
            if fallback is not None:
                async_to_sync(webhook_source_manager.record_webhook_fallback)(fallback)

    # Evaluated here, on the caller's thread, because the flag check reads the database. Only a
    # sweep that polls the API sends the expand, so other syncs skip the check.
    use_parent_gated_expand = (
        not webhook_enabled
        and parent_gated_expand_enabled is not None
        and _parent_gated_expand_field(polling_api_key, endpoint) is not None
        and parent_gated_expand_enabled()
    )

    def items() -> AsyncGenerator[pa.Table] | Iterator[pa.Table]:
        if webhook_enabled:
            # History tables keep every event as its own row; everything else collapses each
            # batch to the latest state per object id and upserts it.
            refetch = WEBHOOK_REFETCH.get(endpoint)
            history_events = events
            table_transformer: Callable[[pa.Table], pa.Table]
            if endpoint == CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME:
                table_transformer = _webhook_history_table_transformer
            elif refetch is not None:
                refetcher = WebhookObjectRefetcher(
                    refetch,
                    logger,
                    client_factory_provider=lambda: _refetch_client_factory(
                        api_key_provider() if api_key_provider is not None else resolve_api_key(),
                        account_id,
                        api_version,
                    ),
                )
                table_transformer = _refetching_webhook_table_transformer(refetcher)
                if history_events is not None:
                    history_events = dataclasses.replace(
                        history_events,
                        complete=lambda rows: [_scrub_client_secrets(obj) for obj in refetcher.complete(rows)],
                    )
            else:
                table_transformer = _webhook_table_transformer
            # Objects grow once their lines or tiers are filled in, after the batch limits were
            # checked, so a batch that completes objects holds no more rows than a list sync chunk.
            batch_row_limit = STRIPE_CHUNK_SIZE if refetch is not None else DEFAULT_BATCH_ROW_LIMIT
            return webhook_source_manager.get_items(
                table_transformer=table_transformer, batch_row_limit=batch_row_limit, events=history_events
            )

        return get_rows(
            api_key=polling_api_key,
            account_id=account_id,
            endpoint=endpoint,
            db_incremental_field_last_value=db_incremental_field_last_value,
            db_incremental_field_earliest_value=db_incremental_field_earliest_value,
            logger=logger,
            should_use_incremental_field=should_use_incremental_field,
            resumable_source_manager=resumable_source_manager,
            api_version=api_version,
            warehouse_parent=warehouse_parent,
            include_zero_balance_customers=include_zero_balance_customers,
            warehouse_table_id=warehouse_table_id,
            use_parent_gated_expand=use_parent_gated_expand,
            on_stopped_early=webhook_source_manager.record_catch_up_incomplete,
            settle_listings=settle_listings,
        )

    # A few Stripe objects carry no timestamp at all, so there is nothing to partition on — the
    # datetime partitioner would KeyError looking for the fallback `created` field.
    partitioned = endpoint not in NON_PARTITIONED_ENDPOINTS

    return SourceResponse(
        items=items,
        primary_keys=PRIMARY_KEYS.get(endpoint, DEFAULT_PRIMARY_KEYS),
        name=endpoint,
        column_hints=column_hints,
        webhook_only=webhook_only,
        # Stripe lists newest first. A backlog read lists oldest first, which is safe because desc mode stages the max value.
        sort_mode="desc",
        partition_count=1 if partitioned else None,  # this enables partitioning
        partition_size=1 if partitioned else None,  # this enables partitioning
        partition_mode="datetime" if partitioned else None,
        partition_format="week" if partitioned else None,
        partition_keys=[incremental_field_name] if partitioned else None,
    )


class StripePermissionError(Exception):
    """Raised when Stripe API key is valid but lacks read permission for one or more resources (403)."""

    def __init__(self, missing_permissions: dict[str, str]):
        self.missing_permissions = missing_permissions
        message = f"Stripe API key lacks permissions for: {', '.join(missing_permissions.keys())}"
        super().__init__(message)


class StripeAuthenticationError(Exception):
    """Raised when Stripe API key itself is invalid (401) — distinct from per-resource permission denial."""

    def __init__(self, stripe_message: str):
        self.stripe_message = stripe_message
        super().__init__(stripe_message)


class StripeTransientError(Exception):
    """Raised when a credential probe fails because Stripe itself was unavailable (a 5xx APIError,
    a connection failure, or a rate limit) rather than because the credentials are wrong. The key
    may be perfectly valid, so callers surface a retry hint instead of Stripe's internal error text
    (e.g. "Error while communicating with one of our backends")."""

    def __init__(self, stripe_message: str):
        self.stripe_message = stripe_message
        super().__init__(stripe_message)


class StripeUnsupportedVersionError(Exception):
    """A table was synced under a pinned API version that does not serve its endpoint."""

    def __init__(self, endpoint: str, api_version: str):
        super().__init__(
            f"Stripe {endpoint} is not available on Stripe API version {api_version}. "
            f"It needs one of: {', '.join(STRIPE_V2_MONEY_MANAGEMENT_VERSIONS)}."
        )


class StripeValidationError(Exception):
    """Raised when one or more resources failed with a non-403, non-transient exception (e.g. an
    unexpected response or schema error) during credential validation. Transient Stripe-side
    failures (5xx, connection, rate limit) raise StripeTransientError instead. Distinct from
    StripePermissionError so callers can decide whether to surface the verbose underlying message —
    permission errors are self-explanatory from the resource name, but unknown errors need the raw
    detail."""

    def __init__(self, errors: dict[str, str], missing_permissions: Optional[dict[str, str]] = None):
        self.errors = errors
        # If we also collected legitimate 403s before hitting the unknown error, keep them on the
        # exception so callers can report both classes of failure in a single message.
        self.missing_permissions = missing_permissions or {}
        message = f"Stripe validation failed for: {', '.join(errors.keys())}"
        super().__init__(message)


def _resolve_to_flat(
    name: str, all_resources: dict[str, Union[StripeResource, StripeNestedResource]]
) -> tuple[str, StripeResource]:
    """Nested resources display as `<nested> (<parent>)` and probe the parent endpoint."""
    entry = all_resources[name]
    if isinstance(entry, StripeNestedResource):
        # Parent_name registration enforced by test_validate_credentials_nested_resources_have_registered_parents.
        parent_entry = cast(StripeResource, all_resources[entry.parent_name])
        return f"{name} ({entry.parent_name})", parent_entry
    return name, entry


def _probe_endpoint(resource: StripeResource) -> tuple[str | None, str | None]:
    """Cheap limit=1 probe. Returns ``(permission_msg, error_msg)``. 401 raises ``StripeAuthenticationError``.

    Exactly one tuple slot is set on failure; both ``None`` means success.
    """
    try:
        resource.method(params={"limit": 1})
        return None, None
    except stripe_lib.AuthenticationError as e:
        raise StripeAuthenticationError(_clean_stripe_error_message(str(e))) from e
    except stripe_lib.PermissionError as e:
        raw = getattr(e, "user_message", None) or str(e)
        return _clean_stripe_error_message(raw), None
    except (stripe_lib.APIError, stripe_lib.APIConnectionError, stripe_lib.RateLimitError) as e:
        # Stripe was unreachable or returned a 5xx/rate-limit — transient and unrelated to the
        # credentials. Fail fast with a distinct error so the caller can tell the user to retry
        # rather than reporting Stripe's internal text as a validation failure.
        raise StripeTransientError(_clean_stripe_error_message(str(e))) from e
    except Exception as e:
        return None, _clean_stripe_error_message(str(e))


# customers.list is in default RAK scopes + OAuth-reachable — cheap auth probe.
_BASIC_AUTH_PROBE_ENDPOINT = CUSTOMER_RESOURCE_NAME


def validate_credentials(
    api_key: str,
    endpoints: Optional[list[str]] = None,
    auth_method: Literal["api_key", "oauth"] = "api_key",
    api_version: Optional[str] = None,
) -> bool:
    """Validate Stripe credentials.

    - ``endpoints=None``: single auth probe. 401 → ``StripeAuthenticationError``, 403 → pass.
    - ``endpoints=[...]``: probe each (nested → parent). Raises Permission/Validation errors.
    """
    client = StripeClient(
        api_key,
        stripe_version=api_version,
        base_addresses=_stripe_base_addresses(),
        http_client=_tracked_stripe_http_client(),
    )
    all_resources = _build_resources(client, logger=None)

    if endpoints is None:
        probe_name, probe_resource = _resolve_to_flat(_BASIC_AUTH_PROBE_ENDPOINT, all_resources)
        # 403 = auth valid, scope missing — not a failure for the basic check.
        _, error_msg = _probe_endpoint(probe_resource)
        if error_msg is not None:
            raise StripeValidationError({probe_name: error_msg})
        return True

    missing_permissions: dict[str, str] = {}
    errors: dict[str, str] = {}
    resources_to_check: list[tuple[str, StripeResource]] = []

    for name in endpoints:
        # OAuth tokens can't call accounts.list (needs Connect platform access). Silent-skip here
        # because this is a pass/fail validation; check_endpoint_permissions renders an explicit
        # "not available for OAuth" reason instead since it feeds the UI.
        if auth_method == "oauth" and name == ACCOUNT_RESOURCE_NAME:
            continue
        # Webhook-only resources (e.g. Discount) have no list API to probe.
        if name in WEBHOOK_ONLY_ENDPOINTS:
            continue
        if name not in all_resources:
            raise StripePermissionError({name: f"{name} does not exist"})
        resources_to_check.append(_resolve_to_flat(name, all_resources))

    for display_name, resource in resources_to_check:
        permission_msg, error_msg = _probe_endpoint(resource)
        if permission_msg is not None:
            missing_permissions[display_name] = permission_msg
        elif error_msg is not None:
            errors[display_name] = error_msg

    # Non-403 errors win but carry 403s along so the caller can report both.
    if errors:
        raise StripeValidationError(errors, missing_permissions=missing_permissions)
    if missing_permissions:
        raise StripePermissionError(missing_permissions)

    return True


def check_endpoint_permissions(
    api_key: str,
    endpoints: list[str],
    auth_method: Literal["api_key", "oauth"] = "api_key",
    api_version: Optional[str] = None,
) -> dict[str, str | None]:
    """Probe each endpoint's read scope. Returns ``{name: None}`` if reachable, ``{name: reason}`` otherwise.

    Never raises for missing permissions (schema UI needs the full picture). 401 still raises.
    """
    client = StripeClient(
        api_key,
        stripe_version=api_version,
        base_addresses=_stripe_base_addresses(),
        http_client=_tracked_stripe_http_client(),
    )
    all_resources = _build_resources(client, logger=None)

    results: dict[str, str | None] = {}
    for name in endpoints:
        if auth_method == "oauth" and name == ACCOUNT_RESOURCE_NAME:
            results[name] = "Account is not available for OAuth-connected Stripe sources"
            continue
        # Webhook-only resources (e.g. Discount) have no list API — treat as reachable.
        if name in WEBHOOK_ONLY_ENDPOINTS:
            results[name] = None
            continue
        if name not in all_resources:
            results[name] = f"{name} is not a known Stripe resource"
            continue

        _, probe_resource = _resolve_to_flat(name, all_resources)
        try:
            permission_msg, error_msg = _probe_endpoint(probe_resource)
        except StripeTransientError as e:
            # A transient Stripe outage isn't a per-endpoint verdict, but this function must return
            # the full picture rather than raise (401 aside), so record it as this endpoint's reason.
            results[name] = e.stripe_message
            continue
        results[name] = permission_msg or error_msg

    return results


def _all_known_webhook_events() -> list[str]:
    """Every Stripe event whose prefix appears in RESOURCE_TO_STRIPE_WEBHOOK_EVENT.
    Re-deriving on each reconcile is what auto-heals webhooks created before the map grew."""
    hints = get_type_hints(WebhookEndpointService.CreateParams, include_extras=True)
    enabled_events_type = hints["enabled_events"]
    list_inner = get_args(enabled_events_type)[0]
    possible_event_values: tuple[str] = get_args(list_inner)

    prefixes_set = set(RESOURCE_TO_STRIPE_WEBHOOK_EVENT.values())
    return [e for e in possible_event_values if any(e.startswith(f"{p}.") for p in prefixes_set)]


def _is_stripe_account_access_error(error: Exception, error_str: str) -> bool:
    """Detect Stripe's account-access/account-mismatch rejection (code ``account_invalid``).

    A restricted key sent with a ``stripe_account`` header that doesn't match the key's own
    account makes Stripe reject the request for the account rather than the webhook scope, so it
    never matches the permission/403/forbidden branch. Surfacing the raw message strands the user;
    classifying it lets us point them at the manual-setup fallback instead.
    """
    if getattr(error, "code", None) == "account_invalid":
        return True
    lowered = error_str.lower()
    return (
        "does not have access to account" in lowered
        or "application access may have been revoked" in lowered
        or "no such account" in lowered
    )


def _is_stripe_webhook_limit_error(error_str: str) -> bool:
    """Detect Stripe's webhook-endpoint cap rejection.

    Stripe caps an account's webhook endpoints and rejects further creates with an
    ``invalid_request_error`` that carries no distinct ``code``, so it never matches the
    permission/403 branch. Classifying it lets us tell the user the cap is the cause and point them
    at the manual-setup fallback instead of surfacing Stripe's raw message.
    """
    lowered = error_str.lower()
    return "maximum of" in lowered and "webhook endpoint" in lowered


def _is_stripe_connected_account_webhook_error(error_str: str) -> bool:
    """Detect Stripe's refusal to manage webhook endpoints on a connected account.

    A Connect request (platform key plus a ``stripe_account`` header, which every OAuth
    connection uses) can never create the endpoint on the connected account, so the message
    carries "permission" and would otherwise land in the generic permission branch and tell the
    user to widen a scope or reconnect. Neither can lift the restriction.
    """
    lowered = error_str.lower()
    return "connected account" in lowered and "webhook endpoint" in lowered


def create_webhook(
    api_key: str,
    stripe_account_id: str | None,
    webhook_url: str,
    *,
    api_version: str,
    auth_method: Literal["api_key", "oauth"] = "api_key",
) -> WebhookCreationResult:
    logger = LOGGER.bind()

    filtered_events = _all_known_webhook_events()

    if not filtered_events:
        return WebhookCreationResult(
            success=False,
            error="Could not determine valid webhook events. Please create the webhook manually.",
        )

    try:
        client = StripeClient(
            api_key,
            stripe_account=stripe_account_id,
            stripe_version=api_version,
            max_network_retries=2,
            base_addresses=_stripe_base_addresses(),
            http_client=_tracked_stripe_http_client(),
        )

        endpoint = client.webhook_endpoints.create(
            params={
                "url": webhook_url,
                "enabled_events": filtered_events,  # type: ignore
                "description": "PostHog data warehouse webhook",
                # Stripe renders delivered events at the account's default version unless the
                # endpoint pins one, so an account on basil or later would send reshaped Invoice /
                # Subscription payloads whose moved fields the canonical schema reads as NULL.
                # The SDK types this as a Literal of the versions it shipped with, hence the ignore.
                "api_version": api_version,  # type: ignore[typeddict-item]
            }
        )

        extra_inputs: dict[str, Any] = {}
        if endpoint.secret:
            extra_inputs["signing_secret"] = endpoint.secret

        return WebhookCreationResult(success=True, extra_inputs=extra_inputs)
    except Exception as e:
        error_str = _clean_stripe_error_message(str(e))
        logger.warning(
            "Failed to create Stripe webhook",
            error=error_str,
        )

        # The SDK's network-error text names the underlying exception and asks the reader to email Stripe support.
        if isinstance(e, stripe_lib.APIConnectionError):
            return WebhookCreationResult(
                success=False,
                error="PostHog couldn't reach Stripe to create the webhook. Select Try again, or set up the webhook manually below.",
            )

        # Check account access before the permission branch — an account-access rejection can carry a
        # 403 and would otherwise be misclassified as a missing webhook scope.
        if _is_stripe_account_access_error(e, error_str):
            return WebhookCreationResult(
                success=False,
                error=(
                    "Stripe rejected the request because your API key isn't authorized for the configured "
                    "Stripe account. The 'Account id' in your source settings only applies to Stripe Connect "
                    "platform accounts — remove or correct it if your key belongs directly to the account, "
                    "then retry. Otherwise, set up the webhook manually below."
                ),
            )

        if _is_stripe_connected_account_webhook_error(error_str):
            return WebhookCreationResult(
                success=False,
                error=(
                    "Stripe doesn't allow creating a webhook endpoint on a connected account. "
                    "Set up the webhook manually below, on your platform account in Stripe."
                ),
            )

        if _is_stripe_webhook_limit_error(error_str):
            return WebhookCreationResult(
                success=False,
                error=(
                    "Your Stripe account has reached its webhook endpoint limit. Delete an unused "
                    "endpoint in the Stripe dashboard (Developers → Webhooks) and retry, or set up "
                    "the webhook manually below."
                ),
            )

        if "permission" in error_str.lower() or "403" in error_str or "forbidden" in error_str.lower():
            if auth_method == "oauth":
                # Stripe refuses an app manifest that requests webhook write, so reconnecting
                # cannot grant it. Manual setup is the only route for an app-connected source.
                return WebhookCreationResult(
                    success=False,
                    error="The PostHog Stripe app cannot create webhooks. Set up the webhook manually below.",
                )
            return WebhookCreationResult(
                success=False,
                error=(
                    "Your Stripe API key can't create webhooks. Give it Write access on Webhook endpoints in "
                    "Stripe, then select Try again, or set up the webhook manually below."
                ),
            )

        return WebhookCreationResult(success=False, error=f"Failed to create webhook automatically: {error_str}")


def delete_webhook(api_key: str, stripe_account_id: str | None, webhook_url: str) -> WebhookDeletionResult:
    logger = LOGGER.bind()

    try:
        client = StripeClient(
            api_key,
            stripe_account=stripe_account_id,
            stripe_version="2024-09-30.acacia",
            max_network_retries=2,
            base_addresses=_stripe_base_addresses(),
            http_client=_tracked_stripe_http_client(),
        )

        endpoints = client.webhook_endpoints.list(params={"limit": 100})

        for endpoint in endpoints.auto_paging_iter():
            if endpoint.url == webhook_url:
                client.webhook_endpoints.delete(endpoint.id)
                return WebhookDeletionResult(success=True)

        return WebhookDeletionResult(success=True)
    except Exception as e:
        error_str = str(e)
        logger.warning(
            "Failed to delete Stripe webhook",
            error=error_str,
        )

        if "permission" in error_str.lower() or "403" in error_str or "forbidden" in error_str.lower():
            return WebhookDeletionResult(
                success=False,
                error="Your Stripe API key doesn't have permission to delete webhooks. Please delete the webhook manually from your Stripe dashboard.",
            )

        return WebhookDeletionResult(success=False, error=f"Failed to delete webhook: {error_str}")


def update_webhook_events(
    api_key: str, stripe_account_id: str | None, webhook_url: str, desired_events: list[str]
) -> WebhookSyncResult:
    """Add `desired_events` to the matching Stripe endpoint, writing only on drift.
    A 403 (missing webhook write scope) returns a failure result rather than raising, so
    callers can enable the table and warn instead of hard-failing."""
    logger = LOGGER.bind()

    if not desired_events:
        return WebhookSyncResult(success=True)

    try:
        client = StripeClient(
            api_key,
            stripe_account=stripe_account_id,
            stripe_version="2024-09-30.acacia",
            max_network_retries=2,
            base_addresses=_stripe_base_addresses(),
            http_client=_tracked_stripe_http_client(),
        )

        endpoints = client.webhook_endpoints.list(params={"limit": 100})

        for endpoint in endpoints.auto_paging_iter():
            if endpoint.url != webhook_url:
                continue

            current = set(endpoint.enabled_events or [])
            # "*" already covers everything.
            if "*" in current:
                return WebhookSyncResult(success=True)

            missing = [e for e in desired_events if e not in current]
            if not missing:
                return WebhookSyncResult(success=True)

            # Merge, don't replace — never drop events the user added themselves.
            merged = sorted(current | set(desired_events))
            client.webhook_endpoints.update(endpoint.id, params={"enabled_events": merged})  # type: ignore
            return WebhookSyncResult(success=True)

        # No matching endpoint — nothing to reconcile (creation is handled elsewhere).
        return WebhookSyncResult(success=True)
    except stripe_lib.PermissionError as e:
        logger.warning("No permission to update Stripe webhook events", error=str(e))
        return WebhookSyncResult(
            success=False,
            error=(
                "Your Stripe API key doesn't have permission to update webhooks. Add the 'Write' permission "
                f"for 'Webhook endpoints' to your API key, or add these events manually: {', '.join(desired_events)}"
            ),
        )
    except Exception as e:
        error_str = _clean_stripe_error_message(str(e))
        logger.warning("Failed to update Stripe webhook events", error=error_str)
        return WebhookSyncResult(success=False, error=f"Failed to update webhook events automatically: {error_str}")


def get_external_webhook_info(api_key: str, stripe_account_id: str | None, webhook_url: str) -> ExternalWebhookInfo:
    try:
        client = StripeClient(
            api_key,
            stripe_account=stripe_account_id,
            stripe_version="2024-09-30.acacia",
            max_network_retries=2,
            base_addresses=_stripe_base_addresses(),
            http_client=_tracked_stripe_http_client(),
        )

        endpoints = client.webhook_endpoints.list(params={"limit": 100})

        for endpoint in endpoints.auto_paging_iter():
            if endpoint.url == webhook_url:
                return ExternalWebhookInfo(
                    exists=True,
                    url=endpoint.url,
                    enabled_events=endpoint.enabled_events,
                    status=endpoint.status,
                    description=endpoint.description,
                    created_at=str(endpoint.created) if endpoint.created else None,
                    api_version=endpoint.api_version,
                )

        return ExternalWebhookInfo(exists=False)
    except Exception as e:
        error_str = str(e)
        if "permission" in error_str.lower() or "403" in error_str or "forbidden" in error_str.lower():
            return ExternalWebhookInfo(
                exists=False,
                error="Your Stripe API key doesn't have permission to read webhooks. Add the 'Read' permission for 'Webhook endpoints' to your API key.",
            )
        return ExternalWebhookInfo(exists=False, error=f"Failed to check webhook status: {error_str}")


@frozen
class WebhookRepin:
    """Outcome of repinning a webhook endpoint's API version by replacement."""

    status: Literal["replaced", "already_pinned", "no_endpoint", "failed"]
    previous_api_version: str | None = None
    signing_secret: str | None = dataclasses.field(default=None, repr=False)
    replaced_endpoint_id: str | None = None
    # Set as soon as Stripe creates the replacement, including on the failure that follows it.
    # Stripe returns the signing secret once, at create, so a caller that loses this id can no
    # longer identify the endpoint it must delete, and the endpoint keeps failing signature checks.
    created_endpoint_id: str | None = None
    error: str | None = None


def create_pinned_webhook_replacement(
    api_key: str,
    stripe_account_id: str | None,
    webhook_url: str,
    *,
    api_version: str,
) -> WebhookRepin:
    """Add a second endpoint on `webhook_url` that is pinned to `api_version`, and return its secret.

    Stripe accepts `api_version` on create only. `POST /v1/webhook_endpoints/{id}` has no such
    parameter, so an endpoint created before we pinned the version can only be moved onto a
    version by replacement.

    This leaves the old endpoint in place on purpose. Stripe delivers every event to both
    endpoints while both exist, and the receiving hog function verifies against the one signing
    secret it stores, so the caller must store the new secret first and delete the old endpoint
    after (`delete_webhook_endpoint`). Each event in that window still has one copy that
    verifies. Deleting first would drop every event until the replacement exists, and Stripe
    only replays a dropped event on a manual resend.
    """
    try:
        client = StripeClient(
            api_key,
            stripe_account=stripe_account_id,
            stripe_version=api_version,
            max_network_retries=2,
            base_addresses=_stripe_base_addresses(),
            http_client=_tracked_stripe_http_client(),
        )

        endpoints = client.webhook_endpoints.list(params={"limit": 100})
        endpoint = next((e for e in endpoints.auto_paging_iter() if e.url == webhook_url), None)

        if endpoint is None:
            return WebhookRepin(status="no_endpoint")

        if endpoint.api_version == api_version:
            return WebhookRepin(status="already_pinned", previous_api_version=endpoint.api_version)

        # Carry the live subscription over, including any event the user added by hand. Only a
        # missing list falls back, because an empty one that fell back would subscribe the
        # replacement to every event the user had turned off.
        enabled_events = endpoint.enabled_events if endpoint.enabled_events is not None else _all_known_webhook_events()

        replacement = client.webhook_endpoints.create(
            params={
                "url": webhook_url,
                "enabled_events": enabled_events,  # type: ignore[typeddict-item]
                "description": endpoint.description or "PostHog data warehouse webhook",
                "api_version": api_version,  # type: ignore[typeddict-item]
            }
        )

        if not replacement.secret:
            return WebhookRepin(
                status="failed",
                created_endpoint_id=replacement.id,
                error=(
                    f"Stripe created endpoint {replacement.id} without returning a signing secret. "
                    "Delete it in Stripe, because nothing can verify its deliveries."
                ),
            )

        return WebhookRepin(
            status="replaced",
            previous_api_version=endpoint.api_version,
            signing_secret=replacement.secret,
            replaced_endpoint_id=endpoint.id,
            created_endpoint_id=replacement.id,
        )
    except Exception as e:
        error_str = _clean_stripe_error_message(str(e))
        if "permission" in error_str.lower() or "403" in error_str or "forbidden" in error_str.lower():
            error_str = (
                f"{error_str} (the API key needs the 'Write' permission for 'Webhook endpoints'; "
                "an app-connected source can never have it)"
            )
        return WebhookRepin(status="failed", error=error_str)


def delete_webhook_endpoint(api_key: str, stripe_account_id: str | None, endpoint_id: str) -> WebhookDeletionResult:
    """Delete one endpoint by id.

    `delete_webhook` matches on URL, which is ambiguous while a replacement shares the URL with
    the endpoint it replaces.
    """
    try:
        client = StripeClient(
            api_key,
            stripe_account=stripe_account_id,
            stripe_version="2024-09-30.acacia",
            max_network_retries=2,
            base_addresses=_stripe_base_addresses(),
            http_client=_tracked_stripe_http_client(),
        )
        client.webhook_endpoints.delete(endpoint_id)
        return WebhookDeletionResult(success=True)
    except Exception as e:
        return WebhookDeletionResult(success=False, error=_clean_stripe_error_message(str(e)))
