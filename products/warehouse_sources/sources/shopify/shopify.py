import re
import json
import threading
import dataclasses
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import requests
import structlog
from requests.exceptions import ChunkedEncodingError
from structlog.types import FilteringBoundLogger
from tenacity import RetryCallState, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter
from tenacity.nap import sleep as retry_sleep

from products.warehouse_sources.sources.sdk import (
    ResumableSourceManager,
    SourceResponse,
    ValidatedRowFilter,
    capture_exception,
    default_request_timeout,
    frozen,
    make_tracked_session,
    retry_with_deadline,
)
from products.warehouse_sources.sources.shopify.constants import CREATED_AT, ID, resolve_schema_name
from products.warehouse_sources.sources.shopify.parallel import FetchedPage, ReadWindow, read_windows
from products.warehouse_sources.sources.shopify.settings import ENDPOINT_CONFIGS
from products.warehouse_sources.sources.shopify.utils import ShopifyGraphQLObject, safe_unwrap, unwrap

from .constants import (
    SHOPIFY_ACCESS_SCOPES_URL,
    SHOPIFY_ACCESS_TOKEN_CHECK,
    SHOPIFY_ACCESS_TOKEN_GRANT,
    SHOPIFY_ACCESS_TOKEN_URL,
    SHOPIFY_API_URL,
    SHOPIFY_API_VERSION_2026_07,
    SHOPIFY_COST_LIMITED_START_PAGE_SIZES,
    SHOPIFY_DEFAULT_PAGE_SIZE,
    SHOPIFY_GRAPHQL_OBJECTS,
    SHOPIFY_MAX_PAGE_SIZE,
    SHOPIFY_MAX_QUERY_COST,
    SHOPIFY_PARALLEL_READ_TIME_FIELDS,
)

logger = structlog.get_logger(__name__)

# Resume phases for the shopify source. "all" is the non-incremental branch;
# "earliest" and "latest" are the two incremental sweeps in shopify_source.get_rows.
PHASE_ALL = "all"
PHASE_EARLIEST = "earliest"
PHASE_LATEST = "latest"
# The "all" read split into `updated_at` windows that are read at once.
PHASE_PARALLEL = "parallel"

# The start of the first window of a parallel read, before any Shopify store existed.
_PARALLEL_READ_EARLIEST = datetime(2000, 1, 1, tzinfo=UTC)

# Raised when Shopify's OAuth token endpoint returns a 4xx that we can't attribute to a more
# specific cause below. The app credentials are invalid or revoked, so re-entering them is the
# only fix. `ShopifySource.get_non_retryable_errors` matches on this exact text to fail the job
# fast. Shopify's own `error`/`error_description` and the status code go to the log rather than
# into the message, which the wizard shows to the user.
SHOPIFY_ACCESS_TOKEN_AUTH_ERROR = (
    "Shopify rejected your app credentials. Check the client ID and secret in your Shopify app and re-enter them here."
)

# Raised on a 4xx whose body reports `error: invalid_client` — the client ID or secret does not
# match a Shopify app. Surfaced separately so the message names the field to fix.
SHOPIFY_ACCESS_TOKEN_INVALID_CLIENT_ERROR = (
    "Shopify rejected your app credentials (invalid_client). Check that the client ID and "
    "secret both come from the same Shopify app, then re-enter them here."
)

# Raised on a 4xx whose body reports `error: unsupported_grant_type` — the app can't use the
# client_credentials grant PostHog mints tokens with. This is the legacy store-admin custom app
# type; PostHog needs a Dev Dashboard app. Surfaced separately so the message points at the fix.
SHOPIFY_ACCESS_TOKEN_UNSUPPORTED_GRANT_ERROR = (
    "This Shopify app does not support the sign-in method PostHog uses "
    "(unsupported_grant_type). Create a Dev Dashboard app by following the PostHog Shopify "
    "docs, then enter its client ID and secret."
)

# Raised on a 4xx whose body reports `error: shop_not_permitted`. Shopify only allows the
# client_credentials grant when the app and the store belong to the same Shopify organization,
# so re-entering credentials can never fix it. Surfaced separately so the message points at the
# organization rather than the credentials.
SHOPIFY_ACCESS_TOKEN_SHOP_NOT_PERMITTED_ERROR = (
    "Shopify doesn't allow this app to connect to this store (shop_not_permitted). The app and "
    "the store must be in the same Shopify organization. In the Shopify Dev Dashboard, open the "
    "organization that contains your store and create the app there."
)

# Raised on a 4xx whose body reports `error: app_not_installed`. The client ID and secret are
# valid, but the app is not installed on this store, so Shopify refuses to mint a token for it.
# Re-entering the credentials cannot fix that; the user must install the app on the store first.
# Surfaced separately so the message points at installing the app rather than the credentials.
SHOPIFY_ACCESS_TOKEN_APP_NOT_INSTALLED_ERROR = (
    "This Shopify app isn't installed on your store, so PostHog can't get an access token. "
    "Install the app on your store, then re-enter the client ID and secret here."
)

# Shopify shows the app's client secret and the Admin API access token on adjacent screens, and
# both are opaque strings, so pasting the secret into the token field is an easy mistake. The
# secret carries a distinct prefix, so reject it here instead of sending it to the Admin API and
# reporting a generic 401 that points at the wrong field.
SHOPIFY_ACCESS_TOKEN_IS_APP_SECRET_ERROR = (
    "That looks like your app's client secret, not an Admin API access token. The access token "
    "starts with 'shpat_' and is shown on your app's API credentials page in your store admin."
)

# Raised when neither authentication method was filled in. The form marks every credential field
# optional because the user supplies one method or the other, so the "at least one method" rule
# cannot be enforced there and is enforced here instead.
SHOPIFY_MISSING_CREDENTIALS_ERROR = (
    "Shopify credentials are incomplete. Enter either an Admin API access token, or the client ID "
    "and secret of a Dev Dashboard app."
)

# Raised when the OAuth token endpoint returns 404 — there is no store at
# `<store-id>.myshopify.com`, so the store id is wrong or the store no longer exists.
# Reconnecting the app can't fix a bad store id, so this is surfaced separately from the
# credentials error above (both are matched by `get_non_retryable_errors` to fail fast).
SHOPIFY_STORE_NOT_FOUND_ERROR = (
    "Couldn't find a Shopify store at that address. Check that your store id (the "
    "'my-store' in 'my-store.myshopify.com') is correct and the store is still active."
)

# Substring of the GraphQL error Shopify returns when the connected access token lacks the
# scope needed to read a field, e.g. "Access denied for fulfillmentOrders field." or
# "Access denied for paymentTerms field. Required access: `read_payment_terms` access scope."
# Retrying can't grant the missing scope — the user must add it to the app — so
# `ShopifySource.get_non_retryable_errors` matches this substring to fail the job fast.
# A response where every error is a denial raises `ShopifyAccessDeniedError` instead, which names
# the scope; this match covers any other response that carries a denial.
# The field name varies, so the match anchors on the stable leading phrase.
SHOPIFY_GRAPHQL_ACCESS_DENIED_ERROR = "Access denied for"

# Shopify's Protected Customer Data restriction — an app can only read PII fields (customer
# names, addresses, emails, phone numbers) when the store's plan grants that access, regardless
# of the token's granted scopes. The plan can't change on retry, so
# `ShopifySource.get_non_retryable_errors` matches this substring to fail the job fast. The
# object name and the docs URL vary per request, so the match anchors on the stable sentence
# in between.
SHOPIFY_GRAPHQL_PII_PLAN_RESTRICTED_ERROR = (
    "Access to personally identifiable information (PII) like customer names, addresses, "
    "emails, phone numbers is only available on Shopify, Advanced, and Plus plans"
)

# Shopify's Admin API returns 402 Payment Required when the store is frozen for an unpaid
# bill — the shop owner must settle their outstanding Shopify balance to unfreeze the store,
# so retrying the import cannot recover. `requests.raise_for_status` renders this as
# "402 Client Error: Payment Required for url: https://<store>.myshopify.com/...".
# `ShopifySource.get_non_retryable_errors` matches on the stable status text (not the
# per-store URL) to fail the job fast.
SHOPIFY_PAYMENT_REQUIRED_ERROR_MATCH = "402 Client Error: Payment Required"

# 404 from the Admin API GraphQL endpoint itself (as opposed to the OAuth token endpoint above) —
# Shopify serves no Admin API at a subdomain with no live store behind it, so the store closed or
# was renamed after the source was connected. Retrying can't bring it back, so
# `ShopifySource.get_non_retryable_errors` matches on the stable status text (not the per-store URL)
# to fail the job fast, with the same copy the token endpoint's 404 uses.
SHOPIFY_GRAPHQL_NOT_FOUND_ERROR_MATCH = "404 Client Error: Not Found"

# 401 from the Admin API GraphQL endpoint itself (as opposed to the OAuth token endpoint
# above) — the token was accepted when minted but is no longer valid for the store, e.g. the
# app was uninstalled or the token revoked mid-sync. Re-minting on retry can't fix that, so
# `ShopifySource.get_non_retryable_errors` matches on the stable status text (not the
# per-store URL) to fail the job fast.
SHOPIFY_GRAPHQL_UNAUTHORIZED_ERROR_MATCH = "401 Client Error: Unauthorized"
# A non-retryable sync error turns the table's sync off, and reconnecting resumes only tables
# that still sync, so these sync-time messages end with re-enabling the sync.
SHOPIFY_GRAPHQL_UNAUTHORIZED_ERROR_MESSAGE = (
    "Shopify no longer accepts your access token. Check that the app is still installed on your "
    "store and your credentials are current, then re-enable the sync."
)
# The denied field can be nested and need a scope other than the table's own read scope.
SHOPIFY_GRAPHQL_ACCESS_DENIED_ERROR_MESSAGE = (
    "Your Shopify access token is missing an access scope this table needs. Add the missing scope "
    "to your Shopify app, update the app on your store and any pasted access token in the source, "
    "then re-enable the sync."
)
# Every missing-scope message starts with this, so `get_non_retryable_errors` can match a
# `ShopifyAccessDeniedError` and keep its message, which names the scope.
SHOPIFY_ACCESS_SCOPE_MISSING_PREFIX = "Your Shopify access token is missing"
SHOPIFY_PAYMENT_REQUIRED_ERROR_MESSAGE = (
    "Your Shopify store is frozen because of an unpaid bill. Settle your balance in Shopify, then re-enable the sync."
)

# The wizard shows these when the token check in `validate_credentials` fails. A supplied Admin API
# access token skips the token endpoint, so this check is the first place a bad token or store id
# surfaces, and the raw `requests` error names the store URL and the HTTP status.
SHOPIFY_ACCESS_TOKEN_REJECTED_ERROR = (
    "Shopify rejected your access token for this store. Copy the Admin API access token again "
    "from the app installed on your store, then reconnect."
)
SHOPIFY_STORE_FROZEN_ERROR = (
    "Your Shopify store is frozen because of an unpaid bill. Settle your balance in Shopify, then reconnect."
)
SHOPIFY_CREDENTIALS_CHECK_ERROR = (
    "PostHog couldn't verify your Shopify credentials. Check your store id and credentials, then try again."
)


@dataclasses.dataclass(frozen=True)
class ShopifyResumeConfig:
    phase: str
    cursor: str
    # Set only in the parallel phase: the state of every window (see `ReadWindow.to_state`).
    windows: list[dict[str, Any]] | None = None


class ShopifyPermissionError(Exception):
    """Raised when the access token can't read some resources.

    `missing_permissions` maps resource -> Shopify's GraphQL error; the surface layer turns it
    into a user message via `missing_permissions_message`.
    """

    def __init__(self, missing_permissions: dict[str, str]):
        self.missing_permissions = missing_permissions
        super().__init__(f"Shopify access token lacks permissions for: {', '.join(missing_permissions)}")


# Shopify names the scope a denied field needs as "Required access: `read_x` access scope."
_REQUIRED_SCOPE_RE = re.compile(r"`(read_\w+|write_\w+)`")


class ShopifyAccessDeniedError(Exception):
    """A sync query asked for a field the token lacks the scope to read.

    The message is what the customer reads, so it names the scope instead of Shopify's raw error.
    """

    def __init__(self, graphql_error: str):
        self.graphql_error = graphql_error
        super().__init__(access_denied_message(graphql_error))


def access_denied_message(graphql_error: str) -> str:
    scopes = list(dict.fromkeys(_REQUIRED_SCOPE_RE.findall(graphql_error)))
    if not scopes:
        return SHOPIFY_GRAPHQL_ACCESS_DENIED_ERROR_MESSAGE
    noun, pronoun = ("scope", "it") if len(scopes) == 1 else ("scopes", "them")
    return (
        f"{SHOPIFY_ACCESS_SCOPE_MISSING_PREFIX} the {', '.join(scopes)} access {noun} this table needs. "
        f"Add {pronoun} to your Shopify app, update the app on your store and any pasted access token in "
        "the source, then re-enable the sync."
    )


def missing_permissions_message(missing_permissions: dict[str, str]) -> str:
    """User-facing summary naming each unreadable resource and the scope it needs."""
    parts = []
    for resource, error in missing_permissions.items():
        scopes = _REQUIRED_SCOPE_RE.findall(error)
        parts.append(f"{resource} (needs {', '.join(scopes)})" if scopes else resource)
    return (
        f"Your Shopify access token can't read {', '.join(parts)}. "
        "Reconnect your Shopify integration and grant the listed access scopes."
    )


# Shopify's GraphQL Admin API rate-limits on a cost-based leaky bucket, so a single bucket
# can take this long to refill from empty (~2000 points at 100/sec on Plus). Cap the throttle
# wait here so a malformed `restoreRate` can't stall the worker past its heartbeat.
_SHOPIFY_MAX_THROTTLE_WAIT_SECONDS = 60.0


class ShopifyRetryableError(Exception):
    """Exception raised when Shopify issues a retryable error (e.g. rate limit, 5xx).

    `retry_after`, when set, is the number of seconds Shopify's throttle status says we
    should wait before the leaky bucket has refilled enough to satisfy the query again.
    """

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def _throttle_retry_after(payload: Any) -> float | None:
    """Seconds to wait for the cost bucket to refill enough for the requested query.

    A throttled response carries `extensions.cost` with the points the query needed
    (`requestedQueryCost`) and how fast the bucket refills (`throttleStatus.restoreRate`),
    which is exactly how long to back off. Returns None when that data is missing or
    malformed so the caller falls back to plain exponential backoff.
    """
    cost, ok = safe_unwrap(payload, path="extensions.cost")
    if not ok or not isinstance(cost, dict):
        return None
    requested = cost.get("requestedQueryCost")
    throttle = cost.get("throttleStatus")
    if not isinstance(requested, int | float) or not isinstance(throttle, dict):
        return None
    available = throttle.get("currentlyAvailable")
    restore_rate = throttle.get("restoreRate")
    if not isinstance(available, int | float) or not isinstance(restore_rate, int | float) or restore_rate <= 0:
        return None
    deficit = requested - available
    if deficit <= 0:
        return None
    return min(deficit / restore_rate, _SHOPIFY_MAX_THROTTLE_WAIT_SECONDS)


def _get_retryable_error(payload: Any) -> ShopifyRetryableError | None:
    """Check if the response indicates a retryable error in the payload (e.g. rate limit, 5xx)"""
    errors, ok = safe_unwrap(payload, path="errors")
    if ok:
        serialized_errors = json.dumps(errors).lower()
        if "throttled" in serialized_errors:
            return ShopifyRetryableError("Shopify: rate limit exceeded...", retry_after=_throttle_retry_after(payload))
        if "internal_server_error" in serialized_errors:
            return ShopifyRetryableError(f"Shopify: internal errors in payload {serialized_errors}")
    currently_available, ok = safe_unwrap(payload, path="extensions.cost.throttleStatus.currentlyAvailable")
    if ok and isinstance(currently_available, int | float):
        # this check is a little liberal. if we find that we are getting rate limited
        # too often might be worth it to check against the requestedCost instead
        if currently_available <= 0:
            return ShopifyRetryableError("Shopify: rate limit exceeded...", retry_after=_throttle_retry_after(payload))
    return None


_shopify_backoff = wait_exponential_jitter(initial=1, max=30)


def _shopify_retry_wait(retry_state: RetryCallState) -> float:
    """Back off exponentially, but never for less than Shopify's reported refill time.

    Plain exponential backoff tops out around 15s across the 5 attempts, which can give up
    while the cost bucket is still draining. When a rate-limit response told us how long the
    bucket needs (see `_throttle_retry_after`), honor that instead.
    """
    backoff = _shopify_backoff(retry_state)
    outcome = retry_state.outcome
    if outcome is not None and not outcome.cancelled():
        exc = outcome.exception()
        if isinstance(exc, ShopifyRetryableError) and exc.retry_after is not None:
            return max(backoff, exc.retry_after)
    return backoff


# The share of Shopify's single-query cost limit that a resized page aims for.
_SHOPIFY_QUERY_COST_TARGET = 0.9
# The share of the store's cost bucket that one request can ask for. Shopify throttles a request
# when the bucket holds less than its requested cost, and every table of the source uses the bucket.
_SHOPIFY_COST_BUCKET_SHARE = 0.5

_SHOPIFY_MAX_COST_EXCEEDED_CODE = "MAX_COST_EXCEEDED"
_SHOPIFY_MAX_COST_EXCEEDED_MESSAGE = "exceeds the single query max cost limit"


class ShopifyQueryCostExceededError(Exception):
    """Shopify rejected the query because its requested cost is above the single-query limit."""


class ShopifyReadStopped(Exception):
    """Raised inside a paged read whose caller stopped wanting rows, to end it without more requests."""


def _is_max_cost_exceeded(errors: Any) -> bool:
    if not isinstance(errors, list):
        return False
    for error in errors:
        if not isinstance(error, dict):
            continue
        extensions = error.get("extensions")
        if isinstance(extensions, dict) and extensions.get("code") == _SHOPIFY_MAX_COST_EXCEEDED_CODE:
            return True
        if _SHOPIFY_MAX_COST_EXCEEDED_MESSAGE in str(error.get("message", "")):
            return True
    return False


def _page_size_for_cost(page_size: int, payload: Any) -> int:
    """The page size that brings the requested cost of this query near Shopify's single-query limit.

    Shopify sizes the requested cost from the `first` arguments, not from the rows it returns, so
    the cost of one page predicts the cost of a larger one. Returns `page_size` when the response
    has no usable cost.
    """
    requested, ok = safe_unwrap(payload, path="extensions.cost.requestedQueryCost")
    if not ok or isinstance(requested, bool) or not isinstance(requested, int | float) or requested <= 0:
        return page_size
    target = SHOPIFY_MAX_QUERY_COST * _SHOPIFY_QUERY_COST_TARGET
    bucket_size, ok = safe_unwrap(payload, path="extensions.cost.throttleStatus.maximumAvailable")
    if ok and not isinstance(bucket_size, bool) and isinstance(bucket_size, int | float) and bucket_size > 0:
        target = min(target, bucket_size * _SHOPIFY_COST_BUCKET_SHARE)
    return min(SHOPIFY_MAX_PAGE_SIZE, int(page_size * target / requested))


@frozen
class ShopifyPage:
    rows: list[Any]
    # The cursor of the page after this one, or None when this is the last page.
    next_cursor: str | None


def iter_shopify_pages(
    url: str,
    sess: requests.Session,
    graphql_object: ShopifyGraphQLObject,
    logger: FilteringBoundLogger,
    query: str | None = None,
    initial_cursor: str | None = None,
    stop: threading.Event | None = None,
) -> Iterator[ShopifyPage]:
    """Yield the pages of one query.

    `stop`, when given, ends the read: no request or retry starts once it is set, and a backoff
    already waiting gives up as soon as it is. A read that only the caller abandons keeps spending
    the store's query budget for as long as its retries last, which a parallel read cannot afford.
    """
    endpoint_config = ENDPOINT_CONFIGS.get(graphql_object.name)

    def wait_unless_stopped(seconds: float) -> None:
        if stop is None:
            retry_sleep(seconds)
        else:
            stop.wait(seconds)

    @retry_with_deadline(
        # Transient network failures (proxy/egress hiccups, connect/read timeouts) surface from
        # `sess.post` as requests ConnectionError/Timeout — e.g. a 504 from the egress proxy tunnel.
        # They're retryable like a 5xx, so reissue the request with backoff instead of failing the
        # whole import. ConnectionError covers ProxyError; Timeout covers connect/read timeouts.
        retry=retry_if_exception_type(
            (ShopifyRetryableError, requests.exceptions.ConnectionError, requests.exceptions.Timeout)
        ),
        stop=stop_after_attempt(5),
        wait=_shopify_retry_wait,
        sleep=wait_unless_stopped,
        reraise=True,
    )
    def execute(vars: dict[str, Any]):
        if stop is not None and stop.is_set():
            raise ShopifyReadStopped(f"Shopify: read of {graphql_object.name} stopped")
        # `post` reads the body eagerly (stream=False), so a connection dropped mid-stream
        # surfaces here as ChunkedEncodingError. It's transient — retry it like a 5xx below.
        try:
            response = sess.post(
                url, json={"query": graphql_object.query, "variables": vars}, timeout=default_request_timeout()
            )
        except ChunkedEncodingError as e:
            raise ShopifyRetryableError(f"Shopify: connection broken while reading response: {e}") from e
        if response.status_code >= 500:
            raise ShopifyRetryableError(
                f"Shopify: internal error from request {response.status_code} {response.reason}"
            )
        if response.status_code == 408:
            # Shopify's edge timed out waiting on the request rather than refusing it; retrying
            # the identical request is the recovery, same as a 5xx.
            raise ShopifyRetryableError(
                f"Shopify: request timeout from request {response.status_code} {response.reason}"
            )
        response.raise_for_status()
        payload = response.json()
        retryable_error = _get_retryable_error(payload)
        if retryable_error:
            raise retryable_error

        if "errors" in payload:
            error_messages = [e.get("message", "") for e in payload["errors"]]
            joined = "; ".join(error_messages)
            if _is_max_cost_exceeded(payload["errors"]):
                raise ShopifyQueryCostExceededError(f"Shopify GraphQL error: {joined}")
            if error_messages and all(SHOPIFY_GRAPHQL_ACCESS_DENIED_ERROR in message for message in error_messages):
                raise ShopifyAccessDeniedError(joined)
            raise Exception(f"Shopify GraphQL error: {joined}")

        if "data" not in payload:
            raise Exception(f"Unexpected graphql response format in Shopify rows read. Keys: {list(payload.keys())}")

        return payload

    starting_page_size = SHOPIFY_COST_LIMITED_START_PAGE_SIZES.get(graphql_object.name, SHOPIFY_DEFAULT_PAGE_SIZE)
    size_page_from_cost = graphql_object.name in SHOPIFY_COST_LIMITED_START_PAGE_SIZES
    vars: dict[str, Any] = {"pageSize": starting_page_size}
    logger.debug(f"Using page size {vars['pageSize']} for object {graphql_object.name}")
    if query:
        vars.update({"query": query})
    if initial_cursor is not None:
        vars.update({"cursor": initial_cursor})
    has_next_page = True
    while has_next_page:
        logger.debug(f"Querying shopify endpoint {graphql_object.name} with vars: {vars}")
        try:
            payload = execute(vars)
        except (
            ShopifyQueryCostExceededError,
            ShopifyRetryableError,
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
        ) as e:
            if not size_page_from_cost or vars["pageSize"] <= starting_page_size:
                raise
            # A grown page can be too costly or too slow for Shopify to answer. The starting size
            # is known to work, so read the same cursor again at that size and stop growing.
            logger.debug(
                f"Shopify could not serve page size {vars['pageSize']} for {graphql_object.name}, "
                f"using {starting_page_size}. {e}"
            )
            size_page_from_cost = False
            vars["pageSize"] = starting_page_size
            continue
        if size_page_from_cost:
            # A size Shopify answered is known to fit, so the cost only ever grows the page. The
            # requested cost is not linear in the page size, and shrinking on it made the size swing.
            next_page_size = max(vars["pageSize"], _page_size_for_cost(vars["pageSize"], payload))
            if next_page_size != vars["pageSize"]:
                logger.debug(
                    f"Changing page size for {graphql_object.name} from {vars['pageSize']} to {next_page_size}. "
                    f"Query cost: {payload['extensions']['cost']}"
                )
                vars["pageSize"] = next_page_size
        data = unwrap(payload, path=f"data.{graphql_object.name}.nodes")
        if endpoint_config is not None:
            if endpoint_config.incremental_field_resolver:
                data = [endpoint_config.incremental_field_resolver(row) for row in data if row.get("discount")]
            if endpoint_config.partition_key_resolver:
                data = [endpoint_config.partition_key_resolver(row) for row in data if row.get("discount")]
        page_info = unwrap(payload, path=f"data.{graphql_object.name}.pageInfo")
        has_next_page = page_info.get("hasNextPage", False)
        # this is intentionally an unsafe lookup so errors surface if expectations aren't met
        next_cursor = page_info["endCursor"] if has_next_page else None
        yield ShopifyPage(rows=data, next_cursor=next_cursor)
        if next_cursor is not None:
            vars.update({"cursor": next_cursor})


def _make_paginated_shopify_request(
    url: str,
    sess: requests.Session,
    graphql_object: ShopifyGraphQLObject,
    logger: FilteringBoundLogger,
    query: str | None = None,
    phase: str = PHASE_ALL,
    initial_cursor: str | None = None,
    resumable_source_manager: ResumableSourceManager[ShopifyResumeConfig] | None = None,
) -> Iterator[list[Any]]:
    for page in iter_shopify_pages(url, sess, graphql_object, logger, query=query, initial_cursor=initial_cursor):
        yield page.rows
        if page.next_cursor is not None:
            # Checkpoint points to the NEXT unfetched page. Because this save happens
            # only after the generator is resumed past `yield data`, a shutdown/crash
            # after yielding can still cause the last yielded page to be re-fetched on
            # resume; primary-key merge semantics dedupe if that happens.
            if resumable_source_manager is not None:
                resumable_source_manager.save_state(ShopifyResumeConfig(phase=phase, cursor=page.next_cursor))


def _parallel_read_windows(
    schema_name: str,
    resume_config: ShopifyResumeConfig | None,
    should_use_incremental_field: bool,
    use_parallel_read: Callable[[], bool] | None,
) -> list[ReadWindow] | None:
    """The windows of a parallel read, or None when the read is paged.

    A read in progress stays on the path that started it, because the cursor of one path means
    nothing to the other. Only a new read asks the flag.
    """
    if resume_config is not None:
        if resume_config.phase != PHASE_PARALLEL or resume_config.windows is None:
            return None
        return [ReadWindow.from_state(state) for state in resume_config.windows]
    # A full refresh is excluded: its windows end at the start time, so a row that changes during
    # the read would be missing from the table until the next run. An incremental run reads it next.
    if (
        not should_use_incremental_field
        or schema_name not in SHOPIFY_PARALLEL_READ_TIME_FIELDS
        or use_parallel_read is None
        or not use_parallel_read()
    ):
        return None
    started_at = datetime.now(UTC).replace(microsecond=0)
    return [ReadWindow(lo=_PARALLEL_READ_EARLIEST, query_hi=started_at, stop_hi=started_at)]


def _read_in_parallel(
    url: str,
    make_session: Callable[[], requests.Session],
    graphql_object: ShopifyGraphQLObject,
    logger: FilteringBoundLogger,
    windows: list[ReadWindow],
    filter_terms: list[str],
    resumable_source_manager: ResumableSourceManager[ShopifyResumeConfig],
) -> Iterator[list[Any]]:
    endpoint_config = ENDPOINT_CONFIGS[graphql_object.name]
    time_field = SHOPIFY_PARALLEL_READ_TIME_FIELDS[graphql_object.name]

    def fetch_pages(window: ReadWindow, stop: threading.Event) -> Iterator[FetchedPage]:
        query = " AND ".join(
            [
                f"{endpoint_config.query_filter}:>='{window.lo.isoformat()}'",
                f"{endpoint_config.query_filter}:<'{window.query_hi.isoformat()}'",
                *filter_terms,
            ]
        )
        # Each window runs on its own thread, and a `requests` session is not safe to share.
        with make_session() as window_sess:
            for page in iter_shopify_pages(
                url, window_sess, graphql_object, logger, query=query, initial_cursor=window.cursor, stop=stop
            ):
                yield FetchedPage(rows=page.rows, next_cursor=page.next_cursor)

    def save_windows(state: list[dict[str, Any]]) -> None:
        resumable_source_manager.save_state(ShopifyResumeConfig(phase=PHASE_PARALLEL, cursor="", windows=state))

    logger.debug(f"Shopify: reading {graphql_object.name} in parallel windows of {endpoint_config.query_filter}")
    yield from read_windows(
        windows,
        fetch_pages,
        row_time=lambda row: datetime.fromisoformat(row[time_field]),
        save_windows=save_windows,
        safe_point=resumable_source_manager.safe_point,
    )


# A Shopify store subdomain is lowercase alphanumerics and hyphens.
_SHOPIFY_SUBDOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# People often paste their store's custom domain here, so the message names that case.
SHOPIFY_INVALID_STORE_ID_ERROR = (
    "Your store id must be the subdomain of your myshopify.com address. Enter the 'my-store' "
    "in 'my-store.myshopify.com', not your store's own domain."
)


def normalize_store_id(raw: str) -> str:
    """Reduce whatever the user pasted to the bare Shopify store subdomain.

    The store id is interpolated into ``https://{}.myshopify.com/...``, so a value
    that already carries a scheme, a path, or the ``.myshopify.com`` suffix builds a
    broken host (e.g. ``store.myshopify.com.myshopify.com`` or a host of ``https``) —
    the single biggest cause of Shopify connection failures. Accepts ``my-store``,
    ``my-store.myshopify.com``, ``https://my-store.myshopify.com`` and the admin
    deep-link ``https://admin.shopify.com/store/my-store``, all returning ``my-store``.

    Raises ``ValueError`` if the result isn't a plain subdomain, which also pins
    outbound traffic to ``*.myshopify.com`` (no breaking out to another host).
    """
    store_id = (raw or "").strip().lower()
    store_id = store_id.removeprefix("https://").removeprefix("http://")
    # Admin deep-link: admin.shopify.com/store/<store-id>[/...]
    if store_id.startswith("admin.shopify.com/store/"):
        store_id = store_id.removeprefix("admin.shopify.com/store/")
    # Drop any path/query/fragment that rode along with a pasted URL.
    store_id = store_id.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    # A trailing dot (FQDN form, e.g. "my-store.myshopify.com.") otherwise defeats the suffix
    # strip below and leaves a value the subdomain regex rejects.
    store_id = store_id.rstrip(".")
    # Strip the domain suffix, looping to collapse an accidental double suffix.
    while store_id.endswith(".myshopify.com"):
        store_id = store_id.removesuffix(".myshopify.com")
    if not _SHOPIFY_SUBDOMAIN_RE.match(store_id):
        raise ValueError(SHOPIFY_INVALID_STORE_ID_ERROR)
    return store_id


@frozen
class _OAuthError:
    code: str | None
    description: str | None


def _parse_oauth_error(response: requests.Response) -> _OAuthError:
    """Shopify's OAuth token endpoint returns `{"error": ..., "error_description": ...}` on a 4xx.
    An edge or proxy can return non-JSON (e.g. an HTML error page) instead, so parse defensively
    and leave the fields None when the body has no usable error code."""
    try:
        body = response.json()
    except ValueError:
        return _OAuthError(code=None, description=None)
    if not isinstance(body, dict):
        return _OAuthError(code=None, description=None)
    error = body.get("error")
    description = body.get("error_description")
    return _OAuthError(
        code=error if isinstance(error, str) else None,
        description=description if isinstance(description, str) else None,
    )


def _access_token_auth_error_message(error_code: str | None) -> str:
    """The user-facing message for a token-endpoint 4xx, chosen from Shopify's `error` code."""
    if error_code == "invalid_client":
        return SHOPIFY_ACCESS_TOKEN_INVALID_CLIENT_ERROR
    if error_code == "unsupported_grant_type":
        return SHOPIFY_ACCESS_TOKEN_UNSUPPORTED_GRANT_ERROR
    if error_code == "shop_not_permitted":
        return SHOPIFY_ACCESS_TOKEN_SHOP_NOT_PERMITTED_ERROR
    if error_code == "app_not_installed":
        return SHOPIFY_ACCESS_TOKEN_APP_NOT_INSTALLED_ERROR
    return SHOPIFY_ACCESS_TOKEN_AUTH_ERROR


@retry_with_deadline(
    # A transient TLS/connection drop on the token endpoint (e.g. SSL EOF, proxy/egress hiccup,
    # connect/read timeout) surfaces from `post` as requests ConnectionError/Timeout — SSLError
    # is a ConnectionError. A connection dropped mid-response surfaces as ChunkedEncodingError,
    # which is a RequestException rather than a ConnectionError, so it must be listed explicitly.
    # A 429/5xx returns a completed response and is raised as ShopifyRetryableError below, so it
    # is listed here too. The adapter's own urllib3 retries back off for only ~1.5s, too short to
    # ride out a multi-second blip. Minting a token is idempotent, so reissue with backoff rather
    # than failing the whole import. 4xx auth failures are raised as plain Exceptions and so are
    # untouched here — they still fail fast.
    retry=retry_if_exception_type(
        (
            ShopifyRetryableError,
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
        )
    ),
    stop=stop_after_attempt(5),
    wait=_shopify_backoff,
    reraise=True,
)
def _get_shopify_access_token(shopify_store_id: str, shopify_client_id: str, shopify_client_secret: str) -> str:
    # Callers pass an already-normalized store id (see normalize_store_id).
    access_token_url = SHOPIFY_ACCESS_TOKEN_URL.format(shopify_store_id)
    access_data = {
        "client_id": shopify_client_id,
        "client_secret": shopify_client_secret,
        "grant_type": SHOPIFY_ACCESS_TOKEN_GRANT,
    }
    # The Accept header is load-bearing: without it Shopify renders 4xx OAuth errors as an HTML
    # page instead of JSON, which leaves `_parse_oauth_error` with no error code to read.
    access_res = make_tracked_session(headers={"Accept": "application/json"}).post(access_token_url, data=access_data)
    if not access_res.ok:
        # A 404 means there's no store at this subdomain — the store id is wrong or the store
        # is gone. Reconnecting the app can't fix that, so point the user at the store id
        # instead of telling them their credentials are bad.
        if access_res.status_code == 404:
            raise Exception(SHOPIFY_STORE_NOT_FOUND_ERROR)
        # Any other 4xx means the app credentials are invalid/revoked — re-auth is the only fix,
        # so surface a non-retryable message. Read Shopify's own `error`/`error_description` to
        # pick the message that names the cause, and log the raw values for support: the message
        # itself is what the wizard shows, so it carries no vendor code or status.
        if 400 <= access_res.status_code < 500 and access_res.status_code != 429:
            oauth_error = _parse_oauth_error(access_res)
            logger.warning(
                "Shopify OAuth token request failed",
                store_id=shopify_store_id,
                status_code=access_res.status_code,
                shopify_error=oauth_error.code,
                shopify_error_description=oauth_error.description,
            )
            raise Exception(_access_token_auth_error_message(oauth_error.code))
        # 429 (rate limit) and 5xx (e.g. a 502 Bad Gateway from Shopify's edge) are transient —
        # retry locally with backoff instead of failing the import, mirroring the GraphQL path.
        raise ShopifyRetryableError(
            f"Failed to retrieve Shopify access token: {access_res.status_code} {access_res.reason}"
        )
    return access_res.json()["access_token"]


# The prefix Shopify puts on an app's client secret, as opposed to the `shpat_` on an Admin API
# access token.
_SHOPIFY_APP_SECRET_PREFIX = "shpss_"


def _resolve_access_token(
    shopify_store_id: str,
    shopify_client_id: str | None,
    shopify_client_secret: str | None,
    shopify_access_token: str | None,
) -> str:
    """The Admin API access token to authenticate with.

    A token the user supplied is used as it is. Shopify issues such a token for one store, so it
    works where `_get_shopify_access_token` cannot. That function uses the `client_credentials`
    grant, which Shopify allows only when the app and the store are in the same Shopify
    organization, and a merchant store often cannot join the organization that holds the app.
    """
    if shopify_access_token:
        if shopify_access_token.startswith(_SHOPIFY_APP_SECRET_PREFIX):
            raise Exception(SHOPIFY_ACCESS_TOKEN_IS_APP_SECRET_ERROR)
        return shopify_access_token
    if not shopify_client_id or not shopify_client_secret:
        raise Exception(SHOPIFY_MISSING_CREDENTIALS_ERROR)
    return _get_shopify_access_token(shopify_store_id, shopify_client_id, shopify_client_secret)


def _get_granted_scopes(store_id: str, sess: requests.Session) -> set[str] | None:
    """The token's granted scope handles, or None on any failure — best-effort so a blip degrades
    the query rather than failing the sync."""
    try:
        res = sess.get(SHOPIFY_ACCESS_SCOPES_URL.format(store_id))
        res.raise_for_status()
        data = res.json()
    except (requests.RequestException, ValueError):
        return None
    scopes = data.get("access_scopes", []) if isinstance(data, dict) else []
    return {scope["handle"] for scope in scopes if isinstance(scope, dict) and "handle" in scope}


# The comparisons Shopify's search syntax has for a date field.
CREATED_AT_FILTER_OPERATORS = (">", ">=", "<", "<=")


def row_filter_search_terms(schema_name: str, row_filters: list[ValidatedRowFilter] | None) -> list[str]:
    """Shopify search terms for the row filters of one resource.

    Raises on a filter that has no search term. A filter that is dropped here would sync every
    row while the schema still shows the filter.
    """
    if not row_filters:
        return []
    endpoint_config = ENDPOINT_CONFIGS.get(schema_name)
    search_field = endpoint_config.created_at_search_field if endpoint_config else None
    terms: list[str] = []
    for row_filter in row_filters:
        if (
            search_field is None
            or row_filter.column != CREATED_AT
            or row_filter.operator not in CREATED_AT_FILTER_OPERATORS
            or not isinstance(row_filter.value, datetime)
        ):
            raise ValueError(
                f"Shopify cannot apply the row filter on {row_filter.column!r} to {schema_name}. "
                "Remove the row filter in the schema's configuration to resume syncing."
            )
        value = row_filter.value if row_filter.value.tzinfo else row_filter.value.replace(tzinfo=UTC)
        terms.append(f"{search_field}:{row_filter.operator}'{value.isoformat()}'")
    return terms


def shopify_source(
    shopify_store_id: str,
    shopify_client_id: str | None,
    shopify_client_secret: str | None,
    graphql_object_name: str,
    db_incremental_field_last_value: Any | None,
    db_incremental_field_earliest_value: Any | None,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[ShopifyResumeConfig],
    api_version: str = SHOPIFY_API_VERSION_2026_07,
    should_use_incremental_field: bool = False,
    shopify_access_token: str | None = None,
    row_filters: list[ValidatedRowFilter] | None = None,
    use_parallel_read: Callable[[], bool] | None = None,
):
    store_id = normalize_store_id(shopify_store_id)
    api_url = SHOPIFY_API_URL.format(store_id, api_version)
    access_token = _resolve_access_token(store_id, shopify_client_id, shopify_client_secret, shopify_access_token)
    schema_name = resolve_schema_name(graphql_object_name)
    filter_terms = row_filter_search_terms(schema_name, row_filters)

    def make_session() -> requests.Session:
        return make_tracked_session(
            headers={"X-Shopify-Access-Token": access_token, "Content-Type": "application/json"},
            redact_values=(access_token,),
        )

    def get_rows():
        sess = make_session()
        graphql_object = SHOPIFY_GRAPHQL_OBJECTS.get(schema_name)
        if not graphql_object:
            raise Exception(f"Shopify object does not exist: {schema_name}")

        # Drop fields the token lacks the scope to read, so a partially scoped token imports the
        # rest instead of hard-failing on "Access denied for <field>". Falls back to the minimal
        # query when scopes can't be detected.
        if graphql_object.protected_query_builder is not None:
            granted_scopes = _get_granted_scopes(store_id, sess)
            if granted_scopes is None:
                granted_scopes = set()
                logger.warning(
                    f"Shopify: could not detect granted scopes for {schema_name}; syncing without protected fields"
                )
            graphql_object = ShopifyGraphQLObject(
                name=graphql_object.name,
                query=graphql_object.protected_query_builder(granted_scopes),
                display_name=graphql_object.display_name,
                permissions_query=graphql_object.permissions_query,
                protected_query_builder=graphql_object.protected_query_builder,
            )

        logger.debug(f"Shopify: reading from resource {schema_name}")

        resume_config = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None

        if not should_use_incremental_field or (
            db_incremental_field_last_value is None and db_incremental_field_earliest_value is None
        ):
            logger.debug(f"Shopify: iterating all objects from source for {schema_name}")
            windows = _parallel_read_windows(
                schema_name, resume_config, should_use_incremental_field, use_parallel_read
            )
            if windows is not None:
                yield from _read_in_parallel(
                    api_url,
                    make_session,
                    graphql_object,
                    logger,
                    windows,
                    filter_terms,
                    resumable_source_manager,
                )
                return
            initial_cursor = (
                resume_config.cursor if resume_config is not None and resume_config.phase == PHASE_ALL else None
            )
            yield from _make_paginated_shopify_request(
                api_url,
                sess,
                graphql_object,
                logger,
                query=" AND ".join(filter_terms) or None,
                phase=PHASE_ALL,
                initial_cursor=initial_cursor,
                resumable_source_manager=resumable_source_manager,
            )
            return

        endpoint_config = ENDPOINT_CONFIGS.get(schema_name)
        # query_filer is ignored if the key isn't present in the endpoint's available query filters
        query_filter = endpoint_config.query_filter if endpoint_config else "created_at"

        # Skip the earliest sweep entirely if we already resumed into the latest sweep.
        resuming_latest = resume_config is not None and resume_config.phase == PHASE_LATEST

        # check for any objects less than the minimum object we already have
        if db_incremental_field_earliest_value is not None and not resuming_latest:
            logger.debug(
                f"Shopify: iterating earliest objects from source: {query_filter} < {db_incremental_field_earliest_value}"
            )
            query = " AND ".join([f"{query_filter}:<'{db_incremental_field_earliest_value}'", *filter_terms])
            initial_cursor = (
                resume_config.cursor if resume_config is not None and resume_config.phase == PHASE_EARLIEST else None
            )
            yield from _make_paginated_shopify_request(
                api_url,
                sess,
                graphql_object,
                logger,
                query=query,
                phase=PHASE_EARLIEST,
                initial_cursor=initial_cursor,
                resumable_source_manager=resumable_source_manager,
            )

        # check for any objects more than the maximum object we already have
        if db_incremental_field_last_value is not None:
            logger.debug(
                f"Shopify: iterating latest objects from source: {query_filter} > {db_incremental_field_last_value}"
            )
            query = " AND ".join([f"{query_filter}:>'{db_incremental_field_last_value}'", *filter_terms])
            initial_cursor = (
                resume_config.cursor if resume_config is not None and resume_config.phase == PHASE_LATEST else None
            )
            yield from _make_paginated_shopify_request(
                api_url,
                sess,
                graphql_object,
                logger,
                query=query,
                phase=PHASE_LATEST,
                initial_cursor=initial_cursor,
                resumable_source_manager=resumable_source_manager,
            )

    endpoint_config = ENDPOINT_CONFIGS.get(schema_name)
    if not endpoint_config:
        raise ValueError(f"Endpoint {schema_name} has no config in shopify/settings.py")
    return SourceResponse(
        items=get_rows,
        primary_keys=[ID],
        # intentionally left as the input object name as the response name needs to match the input name
        name=graphql_object_name,
        partition_count=endpoint_config.partition_count,
        partition_size=endpoint_config.partition_size,
        partition_mode=endpoint_config.partition_mode,
        partition_format=endpoint_config.partition_format,
        partition_keys=endpoint_config.partition_keys,
    )


def _format_graphql_errors(errors: Any) -> str:
    """Join the `message` fields from a Shopify GraphQL `errors` payload into one string."""
    if isinstance(errors, list):
        messages = [error.get("message") if isinstance(error, dict) else str(error) for error in errors]
        joined = "; ".join(message for message in messages if message)
        if joined:
            return joined
    return str(errors)


def _authenticated_session(
    store_id: str,
    client_id: str | None,
    client_secret: str | None,
    api_version: str = SHOPIFY_API_VERSION_2026_07,
    access_token: str | None = None,
) -> tuple[str, requests.Session]:
    """Fetch an access token and return the GraphQL URL plus a session that carries it.

    Shopify carries the version in the URL path, so callers that have a source pin must pass it:
    a 2025-10-pinned source has to validate and probe permissions against 2025-10, not the
    current default. Pre-creation callers omit it and get `default_version`.
    """
    api_url = SHOPIFY_API_URL.format(store_id, api_version)
    access_token = _resolve_access_token(store_id, client_id, client_secret, access_token)
    sess = make_tracked_session(
        headers={"Content-Type": "application/json", "X-Shopify-Access-Token": access_token},
        redact_values=(access_token,),
    )
    return api_url, sess


def _probe_resource_permission(api_url: str, sess: requests.Session, resource: ShopifyGraphQLObject) -> str | None:
    """Probe read access to one resource: None if reachable, else the GraphQL error naming the
    missing scope. Throttle/5xx and HTTP/network failures raise — they aren't permission gaps."""
    res = sess.post(api_url, json={"query": resource.permissions_query})
    res.raise_for_status()
    data = res.json()
    retryable_error = _get_retryable_error(data)
    if retryable_error is not None:
        raise retryable_error
    if "errors" in data:
        return _format_graphql_errors(data["errors"])
    return None


def validate_credentials(
    shopify_store_id: str,
    shopify_client_id: str | None,
    shopify_client_secret: str | None,
    resources: list[str] | None = None,
    api_version: str = SHOPIFY_API_VERSION_2026_07,
    shopify_access_token: str | None = None,
) -> bool:
    """Validate Shopify credentials.

    - resources=None: only verify the access token, so connecting isn't blocked by a table the
      user may not sync (per-table scopes are surfaced via `check_endpoint_permissions` instead).
    - resources=[...]: also verify read access to those resources, raising ShopifyPermissionError
      naming any whose scope is missing.
    """
    store_id = normalize_store_id(shopify_store_id)
    api_url, sess = _authenticated_session(
        store_id, shopify_client_id, shopify_client_secret, api_version, shopify_access_token
    )

    # A valid token can always read the shop resource.
    try:
        res = sess.post(api_url, json={"query": SHOPIFY_ACCESS_TOKEN_CHECK})
    except requests.RequestException as e:
        capture_exception(e)
        raise Exception(SHOPIFY_CREDENTIALS_CHECK_ERROR) from e
    if res.status_code == 401:
        raise Exception(
            SHOPIFY_ACCESS_TOKEN_REJECTED_ERROR if shopify_access_token else SHOPIFY_CREDENTIALS_CHECK_ERROR
        )
    if res.status_code == 402:
        raise Exception(SHOPIFY_STORE_FROZEN_ERROR)
    if res.status_code == 404:
        raise Exception(SHOPIFY_STORE_NOT_FOUND_ERROR)
    try:
        res.raise_for_status()
        data = res.json()
        if "errors" in data:
            raise Exception(f"Shopify credential check returned errors: {_format_graphql_errors(data['errors'])}")
    except Exception as e:
        capture_exception(e)
        raise Exception(SHOPIFY_CREDENTIALS_CHECK_ERROR) from e

    if resources is None:
        return True

    missing_permissions: dict[str, str] = {}
    for name in resources:
        resource = SHOPIFY_GRAPHQL_OBJECTS.get(resolve_schema_name(name))
        if resource is None:
            continue
        error = _probe_resource_permission(api_url, sess, resource)
        if error is not None:
            missing_permissions[name] = error
    if missing_permissions:
        raise ShopifyPermissionError(missing_permissions)
    return True


def check_endpoint_permissions(
    shopify_store_id: str,
    shopify_client_id: str | None,
    shopify_client_secret: str | None,
    endpoints: list[str],
    api_version: str = SHOPIFY_API_VERSION_2026_07,
    shopify_access_token: str | None = None,
) -> dict[str, str | None]:
    """Per-endpoint read-scope probe for the schema picker: {name: None} if reachable, else a
    message naming the missing scope. A throttle/5xx/transport blip on one endpoint leaves that
    table unknown rather than aborting the batch; only failing to obtain the access token raises."""
    store_id = normalize_store_id(shopify_store_id)
    api_url, sess = _authenticated_session(
        store_id, shopify_client_id, shopify_client_secret, api_version, shopify_access_token
    )
    results: dict[str, str | None] = {}
    for name in endpoints:
        resource = SHOPIFY_GRAPHQL_OBJECTS.get(resolve_schema_name(name))
        if resource is None:
            results[name] = None
            continue
        try:
            error = _probe_resource_permission(api_url, sess, resource)
        except (ShopifyRetryableError, requests.RequestException):
            # A throttle/5xx/transport blip on one endpoint isn't a permission verdict. Leave it
            # unknown (reachable) so the rest of the batch keeps its results instead of the whole
            # probe aborting — the real scope check still runs when the user adds that schema.
            error = None
        results[name] = missing_permissions_message({name: error}) if error is not None else None
    return results
