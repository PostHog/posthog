import math
import time
from collections.abc import Iterator
from datetime import (
    UTC,
    date,
    datetime,
    time as datetime_time,
    timedelta,
)
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from requests_oauthlib import OAuth1
from structlog.types import FilteringBoundLogger
from urllib3.exceptions import MaxRetryError

from products.warehouse_sources.sources.sdk import (
    DEFAULT_RETRY,
    NO_RETRY,
    BoundedRetry,
    IntegrationRecord,
    ResumableSourceManager,
    SourceResponse,
    credentials_service,
    frozen,
    make_tracked_session,
    request_deadline,
)
from products.warehouse_sources.sources.twitter_ads.settings import (
    API_VERSION,
    CONVERSION_ATTRIBUTIONS,
    CONVERSION_METRICS,
    ENTITY_TABLES,
    MAX_STATS_BACKFILL_DAYS,
    MISSING_APP,
    MISSING_INTEGRATION,
    PAGE_SIZES,
    PARTITION_KEYS,
    PLACEMENTS,
    PRIMARY_KEYS,
    STATS_ENTITY_REJECTED,
    STATS_METRIC_GROUPS,
    STATS_TABLES,
    TABLE_PARAMS,
    TARGETING_CRITERIA_LINE_ITEM_LIMIT,
    UNSORTED_TABLES,
    VIDEO_AND_CONVERSION_METRIC_GROUPS,
    VIDEO_METRICS,
    WITHOUT_DELETED_TABLES,
    conversion_column,
)

if TYPE_CHECKING:
    from urllib3.response import BaseHTTPResponse


# Synchronous analytics has a 15-minute rate window; leave a minute for the request after reset.
# https://docs.x.com/x-ads-api/fundamentals/rate-limiting
_REQUEST_RETRY_BUDGET_SECONDS = 16 * 60


class _TwitterAdsRetry(BoundedRetry):
    def get_retry_after(self, response: BaseHTTPResponse) -> float | None:
        if retry_after := response.headers.get("Retry-After"):
            return self.parse_retry_after(retry_after)
        if response.status == 429:
            for header in ("x-account-rate-limit-reset", "x-rate-limit-reset"):
                try:
                    reset_at = float(response.headers.get(header, ""))
                except ValueError:
                    continue
                if math.isfinite(reset_at):
                    return max(0.0, reset_at - datetime.now(UTC).timestamp())
        return None

    def _requested_wait(self, response: BaseHTTPResponse | None) -> float:
        # Use the same delay for admission and sleeping, so the deadline rejects an excessive reset.
        if self.respect_retry_after_header and response is not None:
            if retry_after := self.get_retry_after(response):
                return retry_after
        return self.get_backoff_time()


@frozen
class TwitterAdsResumeConfig:
    cursor: str | None = None
    next_date: str | None = None
    end_date: str | None = None
    complete: bool = False
    line_items_cursor: str | None = None
    line_item_ids: str | None = None


@frozen
class _StatsPage:
    payload: dict[str, Any]
    start: date
    end: date
    is_last: bool


# X caps a stats window at 7 days but rejects some exact weeks: one with a fall-back hour, and every week on a
# half-hour-offset account, which X reports as a misleading INVALID_PARAMETER (entity) error.
STATS_WINDOW = timedelta(days=6)

# Cap on how much of X's error body rides along in the exception message.
_MAX_ERROR_DETAIL = 300
_MAX_LOGGED_BODY = 2000


def _account_midnight(day: date, account_timezone: ZoneInfo) -> datetime:
    """Midnight on `day` in the ad account's own timezone, as UTC.

    X requires a DAY-granularity window to start and end at midnight in that timezone, and the
    offset it wants is the one in force on `day` itself. Reusing today's offset for a historical
    window sends an hour past midnight across a daylight-saving boundary, which X answers with a
    400 rather than a shifted result.
    """
    return datetime.combine(day, datetime_time.min, account_timezone).astimezone(UTC)


def _utc_param(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _day_value(values: object, offset: int) -> object:
    return values[offset] if isinstance(values, list) and offset < len(values) else None


def _day_count(values: object, offset: int, column: str) -> int:
    value = _day_value(values, offset)
    if value is None:
        return 0
    if isinstance(value, int | float) and not isinstance(value, bool):
        return int(value)
    raise ValueError(f"X Ads returned a non-numeric value for {column}")


def _video_and_conversion_counts(metrics: dict[str, Any], offset: int) -> dict[str, int]:
    # X sends null for a day without delivery. Zero-fill these columns, because a batch where every
    # row is null makes the warehouse type the column as text for good.
    counts = {key: _day_count(metrics.get(key), offset, key) for key in VIDEO_METRICS}
    for metric in CONVERSION_METRICS:
        attributions = metrics.get(metric)
        if not isinstance(attributions, dict):
            attributions = {}
        for attribution in CONVERSION_ATTRIBUTIONS:
            column = conversion_column(metric, attribution)
            counts[column] = _day_count(attributions.get(attribution), offset, column)
    return counts


def _tweet_row(row: dict[str, Any]) -> dict[str, Any]:
    # Tweets use the legacy "Tue Aug 27 22:22:12 +0000 2019" format, unlike the ISO timestamps of other tables.
    created_at = row.get("created_at")
    if not isinstance(created_at, str):
        return row
    try:
        parsed = datetime.strptime(created_at, "%a %b %d %H:%M:%S %z %Y")
    except ValueError:
        return row
    return {**row, "created_at": _utc_param(parsed.astimezone(UTC))}


def _error_detail(response: requests.Response) -> str:
    """X's own explanation for a failed request, for the message a user and an engineer both read.

    A bare status line says nothing about which parameter X objected to, and the body is the only
    place that appears.
    """
    try:
        body = response.json()
    except ValueError:
        return response.text.strip()[:_MAX_ERROR_DETAIL]

    if not isinstance(body, dict):
        return ""
    errors = body.get("errors") or body.get("operation_errors") or []
    if not isinstance(errors, list):
        return ""
    parts = []
    for error in errors:
        if not isinstance(error, dict):
            continue
        label = error.get("code") or ""
        parameter = error.get("parameter")
        if parameter:
            label = f"{label} ({parameter})" if label else f"({parameter})"
        message = error.get("message") or ""
        parts.append(f"{label}: {message}" if label and message else label or message)
    return "; ".join(part for part in parts if part)[:_MAX_ERROR_DETAIL]


def _is_entity_rejection(response: requests.Response | None) -> bool:
    if response is None or response.status_code != 400:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    errors = body.get("errors") or body.get("operation_errors")
    return (
        isinstance(errors, list)
        and len(errors) == 1
        and isinstance(errors[0], dict)
        and errors[0].get("code") == "INVALID_PARAMETER"
        and errors[0].get("parameter") == "entity"
    )


class TwitterAdsClient:
    def __init__(
        self,
        integration: IntegrationRecord,
        api_version: str = API_VERSION,
        *,
        wait_for_rate_limit_reset: bool = False,
    ) -> None:
        if api_version != API_VERSION:
            raise ValueError("Unsupported X Ads API version")
        if integration.kind != "twitter-ads":
            raise ValueError(MISSING_INTEGRATION)
        token = integration.sensitive_config.get("oauth_token")
        secret = integration.sensitive_config.get("oauth_token_secret")
        if not token or not secret:
            raise ValueError(MISSING_INTEGRATION)
        consumer = credentials_service.get_secrets(["TWITTER_ADS_CONSUMER_KEY", "TWITTER_ADS_CONSUMER_SECRET"])
        consumer_key = consumer["TWITTER_ADS_CONSUMER_KEY"]
        consumer_secret = consumer["TWITTER_ADS_CONSUMER_SECRET"]
        if not consumer_key or not consumer_secret:
            raise ValueError(MISSING_APP)
        self._wait_for_rate_limit_reset = wait_for_rate_limit_reset
        self._retry = (
            _TwitterAdsRetry(
                total=DEFAULT_RETRY.total,
                backoff_factor=DEFAULT_RETRY.backoff_factor,
                status_forcelist=DEFAULT_RETRY.status_forcelist,
                allowed_methods=DEFAULT_RETRY.allowed_methods,
                raise_on_status=False,
            )
            if wait_for_rate_limit_reset
            else DEFAULT_RETRY
        )
        self.session = make_tracked_session(
            allow_redirects=False, redact_values=(token, secret, consumer_secret), retry=NO_RETRY
        )
        self.session.auth = OAuth1(consumer_key, consumer_secret, token, secret)
        self.base_url = f"https://ads-api.x.com/{api_version}"

    def _get_response(self, path: str, params: dict[str, str | int] | None) -> requests.Response:
        url = f"{self.base_url}/{path}"
        retry: BoundedRetry = self._retry
        with request_deadline(
            time.monotonic() + _REQUEST_RETRY_BUDGET_SECONDS if self._wait_for_rate_limit_reset else None
        ):
            while True:
                try:
                    # OAuth1 must prepare each attempt after waiting; adapter retries reuse a stale signature.
                    response = self.session.get(url, params=params, timeout=60)
                except (requests.ConnectionError, requests.Timeout) as error:
                    try:
                        retry = retry.increment("GET", url, error=error)
                    except MaxRetryError:
                        raise error from None
                    retry.sleep()
                    continue
                if not retry.is_retry("GET", response.status_code, has_retry_after="Retry-After" in response.headers):
                    return response
                try:
                    retry = retry.increment("GET", url, response=response.raw)
                except MaxRetryError:
                    return response
                retry.sleep(response.raw)

    def get(self, path: str, params: dict[str, str | int] | None = None) -> dict[str, Any]:
        response = self._get_response(path, params)
        try:
            response.raise_for_status()
        except requests.HTTPError as error:
            # Keep the "<status> Client Error" prefix: `get_non_retryable_errors` matches on it.
            detail = _error_detail(response)
            if detail:
                raise requests.HTTPError(f"{error}. {detail}", response=response, request=error.request) from None
            raise
        if response.status_code != 200:
            raise ValueError("X Ads returned an unexpected response")
        return response.json()

    def pages(
        self, path: str, cursor: str | None = None, *, params: dict[str, str | int] | None = None
    ) -> Iterator[dict[str, Any]]:
        table = path.rsplit("/", 1)[-1]
        page_params: dict[str, str | int] = {"count": PAGE_SIZES.get(table, 1000), **TABLE_PARAMS.get(table, {})}
        if table not in WITHOUT_DELETED_TABLES:
            page_params["with_deleted"] = "true"
        if table not in UNSORTED_TABLES:
            page_params["sort_by"] = "created_at-asc"
        page_params.update(params or {})
        while True:
            page = self.get(path, {**page_params, "cursor": cursor} if cursor else page_params)
            yield page
            cursor = page.get("next_cursor")
            if not cursor:
                break

    def entities(self, account_id: str, table: str) -> list[dict[str, Any]]:
        return [row for page in self.pages(f"accounts/{quote(account_id, safe='')}/{table}") for row in page["data"]]

    def targeting_criteria(
        self, account_path: str, manager: ResumableSourceManager[TwitterAdsResumeConfig], state: TwitterAdsResumeConfig
    ) -> Iterator[list[dict[str, Any]]]:
        def batch(
            line_item_ids: str, line_items_cursor: str | None, cursor: str | None = None
        ) -> Iterator[list[dict[str, Any]]]:
            for page in self.pages(
                f"{account_path}/targeting_criteria", cursor, params={"line_item_ids": line_item_ids}
            ):
                next_cursor = page.get("next_cursor")
                manager.save_state(
                    TwitterAdsResumeConfig(
                        cursor=next_cursor,
                        line_items_cursor=line_items_cursor,
                        line_item_ids=line_item_ids if next_cursor else None,
                        complete=not next_cursor and not line_items_cursor,
                    )
                )
                yield page["data"]

        if state.line_item_ids:
            yield from batch(state.line_item_ids, state.line_items_cursor, state.cursor)
            if not state.line_items_cursor:
                return

        for page in self.pages(
            f"{account_path}/line_items", state.line_items_cursor, params={"count": TARGETING_CRITERIA_LINE_ITEM_LIMIT}
        ):
            next_cursor = page.get("next_cursor")
            if page["data"]:
                yield from batch(",".join(row["id"] for row in page["data"]), next_cursor)
            else:
                manager.save_state(TwitterAdsResumeConfig(line_items_cursor=next_cursor, complete=not next_cursor))
                manager.safe_point()

    def stats_pages(
        self,
        path: str,
        params: dict[str, str | int],
        start: date,
        end: date,
        account_timezone: ZoneInfo,
        logger: FilteringBoundLogger,
        *,
        is_last: bool,
    ) -> Iterator[_StatsPage]:
        try:
            payload = self.get(path, params)
        except requests.HTTPError as error:
            response = error.response
            if response is not None:
                logger.warning("twitter_ads_stats_rejected", params=params, body=response.text[:_MAX_LOGGED_BODY])
            if not _is_entity_rejection(response):
                raise
            entity_ids = str(params["entity_ids"]).split(",")
            if len(entity_ids) > 1:
                for index, entity_id in enumerate(entity_ids):
                    yield from self.stats_pages(
                        path,
                        {**params, "entity_ids": entity_id},
                        start,
                        end,
                        account_timezone,
                        logger,
                        is_last=is_last and index == len(entity_ids) - 1,
                    )
            elif end - start > timedelta(days=1):
                day = start
                while day < end:
                    next_day = day + timedelta(days=1)
                    yield from self.stats_pages(
                        path,
                        {
                            **params,
                            "start_time": _utc_param(_account_midnight(day, account_timezone)),
                            "end_time": _utc_param(_account_midnight(next_day, account_timezone)),
                        },
                        day,
                        next_day,
                        account_timezone,
                        logger,
                        is_last=is_last and next_day == end,
                    )
                    day = next_day
            else:
                raise ValueError(STATS_ENTITY_REJECTED) from error
            return
        yield _StatsPage(payload=payload, start=start, end=end, is_last=is_last)

    @staticmethod
    def stats_rows(
        payload: dict[str, Any],
        start: date,
        end: date,
        placement: str,
        currencies: dict[str, str],
        account_id: str,
        include_video_and_conversions: bool,
    ) -> list[dict[str, Any]]:
        rows = []
        for entity in payload["data"]:
            entity_id = entity["id"]
            for daily in entity["id_data"]:
                if daily.get("segment") is not None:
                    raise ValueError("X Ads returned segmented data for an unsegmented report")
                metrics = daily["metrics"]
                for offset in range((end - start).days):
                    row: dict[str, Any] = {
                        key: _day_value(values, offset)
                        for key, values in metrics.items()
                        if not key.startswith(("video_", "conversion_"))
                    }
                    if include_video_and_conversions:
                        row.update(_video_and_conversion_counts(metrics, offset))
                    for required in ("billed_charge_local_micro", "impressions", "clicks"):
                        row.setdefault(required, None)
                    rows.append(
                        {
                            **row,
                            "entity_id": entity_id,
                            "date": start + timedelta(days=offset),
                            "placement": placement,
                            "currency": currencies[entity_id],
                            "account_id": account_id,
                        }
                    )
        return rows

    def stats(
        self,
        account_id: str,
        table: str,
        manager: ResumableSourceManager[TwitterAdsResumeConfig],
        state: TwitterAdsResumeConfig,
        incremental_since: str | date | datetime | None,
        logger: FilteringBoundLogger,
        include_video_and_conversions: bool,
    ) -> Iterator[list[dict[str, Any]]]:
        metric_groups = STATS_METRIC_GROUPS
        if include_video_and_conversions:
            metric_groups = f"{STATS_METRIC_GROUPS},{VIDEO_AND_CONVERSION_METRIC_GROUPS}"
        account_path = f"accounts/{quote(account_id, safe='')}"
        account = self.get(account_path, {"with_deleted": "true"})["data"]
        account_timezone = ZoneInfo(account["timezone"])
        account_now = datetime.now(account_timezone)
        campaigns = self.entities(account_id, "campaigns")
        funding = {row["id"]: row["currency"] for row in self.entities(account_id, "funding_instruments")}
        campaign_currencies = {row["id"]: funding[row["funding_instrument_id"]] for row in campaigns}
        entities = campaigns if table == "campaign_stats" else self.entities(account_id, "line_items")
        currencies = (
            campaign_currencies
            if table == "campaign_stats"
            else {row["id"]: campaign_currencies[row["campaign_id"]] for row in entities}
        )
        entity_ids = sorted(row["id"] for row in entities)
        if not entity_ids:
            return
        if incremental_since is not None:
            start = date.fromisoformat(str(incremental_since)[:10])
        else:
            created_at = (
                datetime.fromisoformat(account["created_at"].replace("Z", "+00:00")).astimezone(account_timezone).date()
            )
            start = max(created_at, account_now.date() - timedelta(days=MAX_STATS_BACKFILL_DAYS))
        if state.next_date:
            start = date.fromisoformat(state.next_date)
        end = date.fromisoformat(state.end_date) if state.end_date else account_now.date()
        while start < end:
            window_end = min(start + STATS_WINDOW, end)
            # X checks for whole hours in the account's timezone, not UTC, so local midnight on a
            # half-hour offset (18:30Z for UTC+5:30) is valid and a whole UTC hour (19:00Z) is not.
            start_time = _account_midnight(start, account_timezone)
            end_time = _account_midnight(window_end, account_timezone)
            for batch_start in range(0, len(entity_ids), 20):
                for placement in PLACEMENTS:
                    params: dict[str, str | int] = {
                        "entity": STATS_TABLES[table],
                        "entity_ids": ",".join(entity_ids[batch_start : batch_start + 20]),
                        # X's docs say a bare date means midnight in the account's timezone, but
                        # X rejects bare dates for DAY windows on non-UTC accounts with
                        # INVALID_TIME_WINDOW. Send local midnight as a UTC timestamp instead.
                        "start_time": _utc_param(start_time),
                        "end_time": _utc_param(end_time),
                        "granularity": "DAY",
                        "placement": placement,
                        "metric_groups": metric_groups,
                    }
                    for page in self.stats_pages(
                        f"stats/{account_path}",
                        params,
                        start,
                        window_end,
                        account_timezone,
                        logger,
                        is_last=batch_start + 20 >= len(entity_ids) and placement == PLACEMENTS[-1],
                    ):
                        rows = self.stats_rows(
                            page.payload,
                            page.start,
                            page.end,
                            placement,
                            currencies,
                            account_id,
                            include_video_and_conversions,
                        )
                        # Only the final successful page covers the whole window. Stage its cursor
                        # before yielding so a shutdown cannot replay a completed window.
                        if page.is_last:
                            manager.save_state(
                                TwitterAdsResumeConfig(
                                    next_date=window_end.isoformat(),
                                    end_date=end.isoformat(),
                                    complete=window_end == end,
                                )
                            )
                        yield rows
            start = window_end


def twitter_ads_source(
    client: TwitterAdsClient,
    account_id: str,
    table: str,
    manager: ResumableSourceManager[TwitterAdsResumeConfig],
    incremental_since: str | date | datetime | None,
    logger: FilteringBoundLogger,
    include_video_and_conversions: bool = False,
) -> SourceResponse:
    if table not in ENTITY_TABLES and table not in STATS_TABLES:
        raise ValueError("Unknown X Ads table")

    def items() -> Iterator[list[dict[str, Any]]]:
        state = manager.load_state() or TwitterAdsResumeConfig()
        if state.complete:
            return
        account_path = f"accounts/{quote(account_id, safe='')}"
        if table in STATS_TABLES:
            yield from client.stats(
                account_id, table, manager, state, incremental_since, logger, include_video_and_conversions
            )
        elif table == "targeting_criteria":
            yield from client.targeting_criteria(account_path, manager, state)
        else:
            pages = (
                client.pages("accounts", state.cursor, params={"account_ids": account_id})
                if table == "accounts"
                else client.pages(f"{account_path}/{table}", state.cursor)
            )
            for page in pages:
                cursor = page.get("next_cursor")
                manager.save_state(TwitterAdsResumeConfig(cursor=cursor, complete=not cursor))
                rows = page["data"]
                if table == "accounts":
                    rows = [row for row in rows if row["id"] == account_id]
                elif table == "tweets":
                    rows = [_tweet_row(row) for row in rows]
                yield rows

    return SourceResponse(
        name=table,
        items=items,
        primary_keys=PRIMARY_KEYS[table],
        partition_keys=PARTITION_KEYS[table],
        partition_mode="datetime",
        partition_format="month",
        sort_mode=None,
    )
