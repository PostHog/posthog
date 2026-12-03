import json
import hashlib
import datetime as dt
import dataclasses
from collections.abc import Iterator
from typing import Any, Optional

import requests
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from structlog.types import FilteringBoundLogger
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from products.warehouse_sources.sources.aws_cost_explorer.settings import (
    AWS_COST_EXPLORER_ENDPOINTS,
    CE_CONTENT_TYPE,
    CE_ENDPOINT_URL,
    CE_SIGNING_NAME,
    CE_SIGNING_REGION,
    CE_TARGET_PREFIX,
    DEFAULT_LOOKBACK_DAYS,
    CostExplorerEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    BoundedRetry,
    ResumableSourceManager,
    SourceResponse,
    aws_redact_values,
    camel_to_snake,
    capture_exception,
    flatten_nested,
    make_tracked_session,
    sign_aws_request,
)

REQUEST_TIMEOUT_SECONDS = 120
MAX_THROTTLE_ATTEMPTS = 6

# The Cost Explorer API is a POST-only JSON RPC, and the tracked session's default policy only
# retries idempotent verbs — so opt POST in explicitly for the transport-level statuses.
TRANSPORT_RETRY = BoundedRetry(
    total=3,
    backoff_factor=1,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset(["POST"]),
    raise_on_status=False,
)

# AWS returns these as HTTP 400 with the code in the body, so the transport can't see them.
THROTTLING_ERROR_CODES = frozenset(
    {
        "LimitExceededException",
        "RequestLimitExceeded",
        "ThrottlingException",
        "TooManyRequestsException",
    }
)


class AwsCostExplorerError(Exception):
    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class AwsCostExplorerThrottledError(AwsCostExplorerError):
    pass


@dataclasses.dataclass(frozen=True)
class AwsCostExplorerResumeConfig:
    """Where a previous attempt stopped: the request window plus its page token."""

    window_start: str
    next_page_token: Optional[str] = None
    # The dimension or service the saved page belongs to, for operations that slice by one.
    slice_key: Optional[str] = None
    # Every slice is read, so a resumed attempt has nothing left to request.
    completed: bool = False


@dataclasses.dataclass(frozen=True)
class TimeWindow:
    start: dt.date
    end: dt.date


def _to_number(value: Any) -> Any:
    """Cost Explorer returns every numeric as a string; keep non-numerics untouched."""
    if not isinstance(value, str):
        return value
    try:
        return float(value)
    except ValueError:
        return value


def _parse_period(value: Any) -> Optional[dt.datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.UTC)


def coerce_date(value: Any) -> Optional[dt.date]:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str) and value:
        try:
            return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).date()
        except ValueError:
            return None
    return None


def resolve_start_date(
    configured_start_date: Optional[str],
    endpoint_config: CostExplorerEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
    end: dt.date,
) -> dt.date:
    """The earliest date this run asks AWS for.

    Incremental runs rewind behind the stored watermark because Cost Explorer restates recent
    periods until the bill finalizes, but never before the user's configured start date.
    """
    floor = coerce_date(configured_start_date) or (end - dt.timedelta(days=DEFAULT_LOOKBACK_DAYS))
    if endpoint_config.max_lookback_days is not None:
        today = end - dt.timedelta(days=1) if endpoint_config.includes_current_day else end
        floor = max(floor, today - dt.timedelta(days=endpoint_config.max_lookback_days))

    start = floor
    if should_use_incremental_field:
        watermark = coerce_date(db_incremental_field_last_value)
        if watermark is not None:
            start = max(floor, watermark - dt.timedelta(days=endpoint_config.restatement_lookback_days))

    return min(start, end)


def build_windows(start: dt.date, end: dt.date, window_days: int) -> list[TimeWindow]:
    """Split [start, end) into request windows. `end` is exclusive, matching `TimePeriod`."""
    windows: list[TimeWindow] = []
    cursor = start
    while cursor < end:
        stop = min(cursor + dt.timedelta(days=window_days), end)
        windows.append(TimeWindow(start=cursor, end=stop))
        cursor = stop
    return windows


def build_payload(
    endpoint_config: CostExplorerEndpointConfig,
    window: TimeWindow,
    page_token: Optional[str],
    slice_key: Optional[str] = None,
    window_services: Optional[list[str]] = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = dict(endpoint_config.static_payload)
    if endpoint_config.time_scope != "snapshot":
        payload["TimePeriod"] = {"Start": window.start.isoformat(), "End": window.end.isoformat()}
    if endpoint_config.granularity:
        payload["Granularity"] = endpoint_config.granularity
    if endpoint_config.dimensions and slice_key:
        payload["Dimension"] = slice_key
        payload["Context"] = "COST_AND_USAGE"
    if endpoint_config.services and slice_key:
        payload["Filter"] = {"Dimensions": {"Key": "SERVICE", "Values": [slice_key]}}
    if endpoint_config.slice_member and slice_key:
        payload[endpoint_config.slice_member] = slice_key
    if window_services is not None:
        payload["Filter"] = {"Dimensions": {"Key": "SERVICE", "Values": window_services}}
    if endpoint_config.metrics:
        metrics = endpoint_config.metrics
        if endpoint_config.unit_metric_services and slice_key not in endpoint_config.unit_metric_services:
            metrics = tuple(metric for metric in metrics if metric != "Unit")
        payload["Metrics"] = list(metrics)
    if endpoint_config.group_by:
        payload["GroupBy"] = [{"Type": "DIMENSION", "Key": key} for key in endpoint_config.group_by]
    if page_token and endpoint_config.page_token_key:
        payload[endpoint_config.page_token_key] = page_token
    return payload


def _flatten_numbers(prefix: str, obj: dict[str, Any]) -> dict[str, Any]:
    return {column: _to_number(value) for column, value in flatten_nested(obj, prefix=prefix).items()}


def _metric_columns(endpoint_config: CostExplorerEndpointConfig, metrics: dict[str, Any]) -> dict[str, Any]:
    # Driven off the configured metric list rather than the response, so a period AWS omits a
    # metric for still lands with the same columns.
    columns: dict[str, Any] = {}
    for metric in endpoint_config.metrics:
        value = metrics.get(metric) or {}
        columns[f"{camel_to_snake(metric)}_amount"] = _to_number(value.get("Amount"))
        columns[f"{camel_to_snake(metric)}_unit"] = value.get("Unit")
    return columns


def _cost_rows(
    endpoint_config: CostExplorerEndpointConfig, base: dict[str, Any], result: dict[str, Any]
) -> list[dict[str, Any]]:
    group_columns = [camel_to_snake(key) for key in endpoint_config.group_by]
    groups = result.get("Groups") or []

    if not groups:
        row = dict(base)
        row.update(dict.fromkeys(group_columns))
        row.update(_metric_columns(endpoint_config, result.get("Total") or {}))
        return [row]

    rows: list[dict[str, Any]] = []
    for group in groups:
        row = dict(base)
        keys = group.get("Keys") or []
        for index, column in enumerate(group_columns):
            row[column] = keys[index] if index < len(keys) else None
        row.update(_metric_columns(endpoint_config, group.get("Metrics") or {}))
        rows.append(row)
    return rows


def _dimension_rows(dimension: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in body.get("DimensionValues") or []:
        # LINKED_ACCOUNT values carry the account name as a `description` attribute. Attributes are
        # labels, so they skip the numeric coercion a name like `0010` would not survive.
        row: dict[str, Any] = {"dimension": dimension, "value": item.get("Value")}
        row.update({camel_to_snake(key): value for key, value in (item.get("Attributes") or {}).items()})
        rows.append(row)
    return rows


def _slice_column(endpoint_config: CostExplorerEndpointConfig, slice_key: Optional[str]) -> dict[str, Any]:
    return {camel_to_snake(endpoint_config.slice_member): slice_key} if endpoint_config.slice_member else {}


def _item_rows(
    endpoint_config: CostExplorerEndpointConfig, body: dict[str, Any], slice_key: Optional[str]
) -> list[dict[str, Any]]:
    nested = {member for member, _ in endpoint_config.nested_keys}
    labels = dict(endpoint_config.label_members)
    rows: list[dict[str, Any]] = []
    for item in body.get(endpoint_config.result_key) or []:
        # GetSavingsPlansUtilizationDetails reports one TimePeriod for the whole response.
        period = item.get("TimePeriod") or body.get("TimePeriod") or {}
        row: dict[str, Any] = {
            "period_start": _parse_period(period.get("Start")),
            "period_end": _parse_period(period.get("End")),
        }
        if endpoint_config.granularity:
            row["granularity"] = endpoint_config.granularity
        row.update(_slice_column(endpoint_config, slice_key))
        for key, value in item.items():
            if key == "TimePeriod" or key in nested:
                continue
            if key in labels:
                row.update(flatten_nested(value or {}, prefix=labels[key]))
            elif not isinstance(value, dict):
                row[camel_to_snake(key)] = _to_number(value)
        for member, prefix in endpoint_config.nested_keys:
            row.update(_flatten_numbers(prefix, item.get(member) or {}))
        rows.append(row)
    return rows


def _recommendation_key(row: dict[str, Any]) -> str:
    # The key covers every identifying column, so it ignores the estimates and usage figures.
    identity = {
        column: value
        for column, value in row.items()
        if column
        in (
            "service",
            "savings_plans_type",
            "account_scope",
            "lookback_period_in_days",
            "term_in_years",
            "payment_option",
            "account_id",
        )
        or column.startswith(
            ("service_specification_", "instance_details_", "reserved_capacity_details_", "savings_plans_details_")
        )
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()


def _record_rows(
    endpoint_config: CostExplorerEndpointConfig, body: dict[str, Any], slice_key: Optional[str]
) -> list[dict[str, Any]]:
    base = _slice_column(endpoint_config, slice_key)
    base.update(flatten_nested(body.get("Metadata") or {}, prefix="metadata"))
    records = body.get(endpoint_config.result_key) or []
    if isinstance(records, dict):
        records = [records]
    rows: list[dict[str, Any]] = []
    for record in records:
        if endpoint_config.detail_member is None:
            rows.append({**base, **flatten_nested(record)})
            continue

        parent = {
            **base,
            **flatten_nested(
                {
                    key: value
                    for key, value in record.items()
                    # The summary totals the details, which are already rows of their own.
                    if key not in (endpoint_config.detail_member, endpoint_config.summary_member)
                },
            ),
        }
        for detail in record.get(endpoint_config.detail_member) or []:
            rows.append({**parent, **flatten_nested(detail)})

    if endpoint_config.synthetic_key:
        for row in rows:
            row["recommendation_key"] = _recommendation_key(row)
    return rows


def normalize_results(
    endpoint_config: CostExplorerEndpointConfig, body: dict[str, Any], slice_key: Optional[str] = None
) -> list[dict[str, Any]]:
    if endpoint_config.dimensions and slice_key is not None:
        return _dimension_rows(slice_key, body)
    if endpoint_config.row_shape == "items":
        return _item_rows(endpoint_config, body, slice_key)
    if endpoint_config.row_shape == "records":
        return _record_rows(endpoint_config, body, slice_key)

    rows: list[dict[str, Any]] = []

    for result in body.get(endpoint_config.result_key) or []:
        period = result.get("TimePeriod") or {}
        base: dict[str, Any] = {
            "period_start": _parse_period(period.get("Start")),
            "period_end": _parse_period(period.get("End")),
            "granularity": endpoint_config.granularity,
        }

        if not endpoint_config.nested_keys:
            # Recent periods come back estimated and are restated later; the lookback rewind
            # re-merges them once finalized. Only the cost operations report it.
            base["estimated"] = result.get("Estimated")
            rows.extend(_cost_rows(endpoint_config, base, result))
            continue

        row = dict(base)
        if endpoint_config.services:
            row["service"] = slice_key
        for member, prefix in endpoint_config.nested_keys:
            row.update(_flatten_numbers(prefix, result.get(member) or {}))
        rows.append(row)

    return rows


def _error_code(response: requests.Response) -> str:
    header = response.headers.get("x-amzn-ErrorType") or ""
    if header:
        return header.split(":")[0].split("#")[-1]
    try:
        body = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    raw = body.get("__type") or body.get("code") or f"HTTP {response.status_code}"
    return str(raw).split("#")[-1]


def _error_message(response: requests.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:500]
    message = body.get("message") or body.get("Message") or ""
    return str(message)[:500]


def error_for_response(response: requests.Response) -> AwsCostExplorerError:
    code = _error_code(response)
    text = f"AWS Cost Explorer request failed: {code} - {_error_message(response)}"
    # 429/5xx are already retried by the tracked transport; only the app-level throttling codes
    # (returned as HTTP 400) need a second, bounded retry here.
    if code in THROTTLING_ERROR_CODES:
        return AwsCostExplorerThrottledError(text, code)
    return AwsCostExplorerError(text, code)


def make_session(credentials: Credentials) -> requests.Session:
    return make_tracked_session(retry=TRANSPORT_RETRY, redact_values=aws_redact_values(credentials))


@retry(
    retry=retry_if_exception_type(AwsCostExplorerThrottledError),
    stop=stop_after_attempt(MAX_THROTTLE_ATTEMPTS),
    wait=wait_exponential_jitter(initial=5, max=120),
    reraise=True,
)
def send_operation(
    session: requests.Session,
    credentials: Credentials,
    operation: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Sign one Cost Explorer JSON-RPC call with SigV4 and send it over the tracked session."""
    body = json.dumps(payload).encode()
    aws_request = AWSRequest(
        method="POST",
        url=CE_ENDPOINT_URL,
        data=body,
        headers={
            "Content-Type": CE_CONTENT_TYPE,
            "X-Amz-Target": f"{CE_TARGET_PREFIX}.{operation}",
        },
    )
    sign_aws_request(aws_request, credentials, CE_SIGNING_NAME, CE_SIGNING_REGION)

    response = session.post(
        CE_ENDPOINT_URL,
        data=body,
        headers=dict(aws_request.headers.items()),
        timeout=REQUEST_TIMEOUT_SECONDS,
    )

    if response.status_code >= 400:
        raise error_for_response(response)

    return response.json()


# AWS error code -> the message the setup wizard shows. AWS answers a denied `GetCostAndUsage`
# with the calling identity's IAM ARN (and so its account id) in the response text, so the raw
# error can never be surfaced. `AwsCostExplorerSource.get_non_retryable_errors` reuses these for
# the sync path, keyed on the stringified error.
VALIDATION_ERROR_MESSAGES: dict[str, str] = {
    "UnrecognizedClientException": "AWS rejected the access key. Please check the access key ID and secret access key, and that the key is still active.",
    "InvalidClientTokenId": "AWS rejected the access key. Please check the access key ID and secret access key, and that the key is still active.",
    "SignatureDoesNotMatch": "AWS rejected the request signature. Please re-enter the secret access key.",
    "InvalidSignatureException": "AWS rejected the request signature. If you are using temporary credentials, the session token has expired.",
    "IncompleteSignatureException": "AWS rejected the request signature. The access key ID or secret access key may have extra whitespace, such as a copied trailing space or newline. Please re-enter the credentials.",
    "ExpiredTokenException": "The AWS session token has expired. Please reconnect with fresh credentials.",
    "AccessDeniedException": "These AWS credentials are missing Cost Explorer permissions. Grant ce:GetCostAndUsage, ce:GetCostAndUsageWithResources, ce:GetDimensionValues, ce:GetReservationUtilization, ce:GetReservationCoverage, ce:GetSavingsPlansUtilization, ce:GetSavingsPlansUtilizationDetails, ce:GetSavingsPlansCoverage, ce:GetCostForecast, ce:GetRightsizingRecommendation, ce:GetReservationPurchaseRecommendation and ce:GetSavingsPlansPurchaseRecommendation to the IAM user or role. Rightsizing recommendations also need to be turned on in Cost Explorer preferences.",
    "DataUnavailableException": "AWS has no Cost Explorer data for the requested dates. Cost Explorer has to be enabled on the account, and it can take up to 24 hours to prepare data.",
    "BillExpirationException": "The requested dates are older than the data AWS keeps. Move the start date forward and try again.",
}

# AWS raises a ValidationException with this text when the connected credentials are a
# linked/member account asking for a metric that includes discounts (amortized or net costs).
# Only the management (payer) account, or a linked account with "View Discounts" turned on in
# Cost Explorer preferences, can see those metrics, so retrying never changes the outcome.
DISCOUNT_PERMISSION_ERROR_MESSAGE = (
    "Linked accounts without permissions to view discounts may not query for this metric"
)

DISCOUNT_PERMISSION_ERROR_RESOLUTION = (
    "This AWS account can't view amortized or net cost metrics. Connect the AWS management (payer) account, "
    'or turn on "View Discounts" for this linked account in Cost Explorer preferences, to sync these metrics.'
)


def is_discount_permission_error(error: AwsCostExplorerError) -> bool:
    return error.code == "ValidationException" and DISCOUNT_PERMISSION_ERROR_MESSAGE in str(error)


TRANSIENT_VALIDATION_ERROR = "AWS Cost Explorer is busy or temporarily unavailable. Wait a moment and try again."

GENERIC_VALIDATION_ERROR = (
    "AWS didn't accept the Cost Explorer request. Check that the access key or IAM role can read Cost "
    "Explorer, then try again."
)


def validate_credentials(credentials: Credentials) -> tuple[bool, Optional[str]]:
    """One cheap `GetCostAndUsage` probe — the exact permission every table needs."""

    end = dt.datetime.now(dt.UTC).date() + dt.timedelta(days=1)
    payload = {
        "TimePeriod": {"Start": (end - dt.timedelta(days=2)).isoformat(), "End": end.isoformat()},
        "Granularity": "DAILY",
        "Metrics": ["UnblendedCost"],
    }

    try:
        send_operation(
            make_session(credentials),
            credentials,
            "GetCostAndUsage",
            payload,
        )
    except AwsCostExplorerError as error:
        code = error.code or ""
        if code in VALIDATION_ERROR_MESSAGES:
            return False, VALIDATION_ERROR_MESSAGES[code]
        if code in THROTTLING_ERROR_CODES or code.startswith("HTTP 5"):
            return False, TRANSIENT_VALIDATION_ERROR
        # An AWS code we don't have copy for: keep the detail where we can still debug from it.
        capture_exception(error)
        return False, GENERIC_VALIDATION_ERROR
    except Exception:
        return False, "Could not reach the AWS Cost Explorer API"

    return True, None


def _resume_index(
    slices: list[tuple[TimeWindow, Optional[str]]],
    resume: Optional[AwsCostExplorerResumeConfig],
    match_window: bool = True,
) -> tuple[int, Optional[str]]:
    """Where to pick up. A saved slice that no longer exists (the range moved) restarts the run."""
    if resume is None:
        return 0, None

    for index, (window, slice_key) in enumerate(slices):
        if slice_key == resume.slice_key and (not match_window or window.start.isoformat() == resume.window_start):
            return index, resume.next_page_token

    return 0, None


def _next_cursor(
    slices: list[tuple[TimeWindow, Optional[str]]], position: int, page_token: Optional[str]
) -> AwsCostExplorerResumeConfig:
    """The request after the page just read: its next page, the next slice, or none."""
    window, slice_key = slices[position]
    if page_token:
        return AwsCostExplorerResumeConfig(
            window_start=window.start.isoformat(), next_page_token=page_token, slice_key=slice_key
        )
    if position + 1 < len(slices):
        next_window, next_slice_key = slices[position + 1]
        return AwsCostExplorerResumeConfig(window_start=next_window.start.isoformat(), slice_key=next_slice_key)
    return AwsCostExplorerResumeConfig(window_start=window.start.isoformat(), slice_key=slice_key, completed=True)


def list_window_services(session: requests.Session, credentials: Credentials, window: TimeWindow) -> list[str]:
    services: list[str] = []
    page_token: Optional[str] = None
    while True:
        payload: dict[str, Any] = {
            "TimePeriod": {"Start": window.start.isoformat(), "End": window.end.isoformat()},
            "Dimension": "SERVICE",
            "Context": "COST_AND_USAGE",
        }
        if page_token:
            payload["NextPageToken"] = page_token
        body = send_operation(session, credentials, "GetDimensionValues", payload)
        services.extend(item["Value"] for item in body.get("DimensionValues") or [] if item.get("Value"))
        page_token = body.get("NextPageToken")
        if not page_token:
            return services


def get_rows(
    credentials: Credentials,
    start_date: Optional[str],
    endpoint: str,
    resumable_source_manager: ResumableSourceManager[AwsCostExplorerResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
    logger: FilteringBoundLogger,
) -> Iterator[list[dict[str, Any]]]:
    endpoint_config = AWS_COST_EXPLORER_ENDPOINTS[endpoint]

    session = make_session(credentials)

    # `End` is exclusive. Cost-and-usage operations report today's partial figures (flagged
    # estimated), so their window reaches into tomorrow; the utilization operations have no
    # data for the current, still-in-progress day and reject a window that includes it.
    today = dt.datetime.now(dt.UTC).date()
    if endpoint_config.time_scope == "forecast":
        windows = [TimeWindow(start=today, end=today + dt.timedelta(days=endpoint_config.forecast_days))]
    elif endpoint_config.time_scope == "snapshot":
        # The request carries no TimePeriod; the window only labels the resume state.
        windows = [TimeWindow(start=today, end=today)]
    else:
        end = today + dt.timedelta(days=1) if endpoint_config.includes_current_day else today
        start = resolve_start_date(
            start_date, endpoint_config, should_use_incremental_field, db_incremental_field_last_value, end
        )
        windows = build_windows(start, end, endpoint_config.window_days)
    if not windows:
        resumable_source_manager.clear_state()
        return

    slice_keys: tuple[Optional[str], ...] = (
        endpoint_config.dimensions or endpoint_config.services or endpoint_config.slice_values or (None,)
    )
    slices = [(window, slice_key) for window in windows for slice_key in slice_keys]

    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    if resume is not None and resume.completed:
        resumable_source_manager.clear_state()
        return
    # Snapshot and forecast runs have one window, labelled with the day the run started, so a
    # resume after midnight UTC must still find its slice.
    index, page_token = _resume_index(slices, resume, match_window=endpoint_config.time_scope == "history")
    if resume is not None:
        logger.debug(f"Resuming AWS Cost Explorer sync. endpoint={endpoint}, window={slices[index][0].start}")

    # A resumed run already served the slices before `index`, so it never counts as fully rejected.
    served_any_slice = index > 0
    discount_error: Optional[AwsCostExplorerError] = None

    for position in range(index, len(slices)):
        window, slice_key = slices[position]
        window_services: Optional[list[str]] = None
        if endpoint_config.filter_by_window_services:
            window_services = list_window_services(session, credentials, window)
            if not window_services:
                page_token = None
                resumable_source_manager.safe_point()
                continue

        while True:
            try:
                body = send_operation(
                    session,
                    credentials,
                    endpoint_config.operation,
                    build_payload(endpoint_config, window, page_token, slice_key, window_services),
                )
            except AwsCostExplorerError as error:
                # AWS refuses a linked account without discount visibility only the metrics that
                # include discounts. Skip those slices so the metrics AWS serves still sync.
                if not endpoint_config.slice_values or not is_discount_permission_error(error):
                    raise
                logger.warning(
                    f"Skipping AWS Cost Explorer slice: the account can't view discounts. endpoint={endpoint}, slice={slice_key}"
                )
                discount_error = error
                break
            served_any_slice = True
            rows = normalize_results(endpoint_config, body, slice_key)
            page_token = body.get(endpoint_config.page_token_key) if endpoint_config.page_token_key else None
            resumable_source_manager.save_state(_next_cursor(slices, position, page_token))
            if rows:
                yield rows
            resumable_source_manager.safe_point()

            if not page_token:
                break

        page_token = None

    if discount_error is not None and not served_any_slice:
        # Nothing synced, so fail with the error `get_non_retryable_errors` maps to the fix.
        raise discount_error

    resumable_source_manager.clear_state()


def aws_cost_explorer_source(
    credentials: Credentials,
    start_date: Optional[str],
    endpoint: str,
    resumable_source_manager: ResumableSourceManager[AwsCostExplorerResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
    logger: FilteringBoundLogger,
) -> SourceResponse:
    endpoint_config = AWS_COST_EXPLORER_ENDPOINTS[endpoint]
    has_period = not endpoint_config.dimensions and endpoint_config.time_scope != "snapshot"

    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(
            credentials=credentials,
            start_date=start_date,
            endpoint=endpoint,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
            logger=logger,
        ),
        primary_keys=endpoint_config.primary_key,
        partition_keys=["period_start"] if has_period else None,
        partition_mode="datetime" if has_period else None,
        partition_format="month" if has_period else None,
        sort_mode="asc",
    )
