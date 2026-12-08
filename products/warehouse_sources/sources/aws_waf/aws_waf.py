import re
import json
import hashlib
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import requests
import structlog
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from tenacity import RetryCallState, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

from products.warehouse_sources.sources.aws_waf._config import AwsWafSourceConfig
from products.warehouse_sources.sources.aws_waf.settings import (
    ACCESS_DENIED_CODES,
    AWS_WAF_ENDPOINTS,
    BOT_TRAFFIC_TOP_PATHS,
    CLOUDWATCH_SERVICE,
    ERROR_MESSAGES,
    LIST_CALLS,
    MANAGED_KEY_AGGREGATES,
    MANAGED_RULE_GROUPS,
    METRICS_HISTORY,
    METRICS_NAMESPACE,
    METRICS_PER_REQUEST,
    METRICS_PERIOD_SECONDS,
    MONETIZATION_CURRENCY,
    MONETIZATION_HISTORY,
    MONETIZATION_TABLES,
    NO_CAPTURE_TABLES,
    PAGE_SIZE,
    PRIMARY_KEYS,
    PROTECTED_RESOURCE_TYPES,
    RATE_BASED_MANAGED_KEYS,
    REDACTED_HEADERS,
    REQUEST_METRICS,
    REVENUE_INTERVAL,
    REVENUE_PAGE_SIZE,
    SAMPLED_REQUESTS,
    SAMPLED_REQUESTS_MAX_ITEMS,
    SAMPLED_REQUESTS_WINDOW,
    SETTLEMENT_PAGE_SIZE,
    SETTLEMENT_RECORDS,
    TABLE_PERMISSIONS,
    TOP_BOTS_PER_PATH,
    TOP_PATHS_HISTORY_DAYS,
    TOP_PATHS_LIMIT,
    TOP_PATHS_WINDOW_ERRORS,
    WAF_API_VERSION,
    WAFV2_SERVICE,
    WEB_ACL_RESOURCES,
    AwsService,
)
from products.warehouse_sources.sources.sdk import (
    SourceResponse,
    aws_redact_values,
    camel_to_snake,
    frozen,
    make_tracked_session,
    parse_datetime_value,
    probe_status_message,
    resolve_incremental_start,
    retry_with_deadline,
    sign_aws_request,
)

if TYPE_CHECKING:
    from products.warehouse_sources.sources.sdk import ResumableSourceManager

logger = structlog.get_logger(__name__)


@frozen
class AwsWafResumeConfig:
    next_marker: str | None = None
    # Epoch seconds of the newest settlement read, so an interrupted backfill restarts there.
    last_timestamp: float | None = None
    # Ids of the settlements at `last_timestamp` that are already yielded, so a resumed run skips them.
    boundary_ids: list[str] | None = None
    # Id of the last web ACL of the current page whose rows are yielded, for tables that yield one web ACL at a time.
    web_acl_done: str | None = None


class AwsWafError(Exception):
    def __init__(self, code: str, message: str, status_code: int | None = None) -> None:
        super().__init__(f"AWS WAF request failed: {code} - {message}")
        self.code = code
        self.status_code = status_code


class AwsWafRetryableError(AwsWafError):
    def __init__(self, code: str, message: str, retry_after: float = 0, status_code: int | None = None) -> None:
        super().__init__(code, message, status_code)
        self.retry_after = retry_after


def error_for_response(response: requests.Response) -> AwsWafError:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    raw_code = response.headers.get("x-amzn-ErrorType") or body.get("__type") or body.get("code")
    code = str(raw_code or f"HTTP {response.status_code}").split(":")[0].rsplit("#", 1)[-1]
    message = str(body.get("message") or body.get("Message") or "AWS could not complete the request.")[:500]
    if (
        response.status_code == 429
        or response.status_code >= 500
        or (response.status_code == 400 and code in {"ThrottlingException", "Throttling", "RequestLimitExceeded"})
    ):
        retry_after = 0.0
        if header := response.headers.get("Retry-After"):
            try:
                retry_after = min(Retry().parse_retry_after(header), 60)
            except InvalidHeader:
                pass
        return AwsWafRetryableError(code, message, retry_after, response.status_code)
    return AwsWafError(code, message, response.status_code)


def retry_wait(state: RetryCallState) -> float:
    error = state.outcome.exception() if state.outcome else None
    delay = wait_exponential_jitter(initial=1, max=60)(state)
    return max(delay, error.retry_after) if isinstance(error, AwsWafRetryableError) else delay


def utc_now() -> datetime:
    return datetime.now(UTC)


def snake_keys(data: dict[str, Any]) -> dict[str, Any]:
    return {camel_to_snake(key): value for key, value in data.items()}


def from_epoch(value: Any) -> datetime | None:
    return datetime.fromtimestamp(value, UTC) if isinstance(value, int | float) else None


class AwsWafClient:
    def __init__(
        self,
        config: AwsWafSourceConfig,
        credentials: Credentials,
        api_version: str = WAF_API_VERSION,
        service: AwsService = WAFV2_SERVICE,
        capture: bool = True,
    ) -> None:
        if api_version != WAF_API_VERSION:
            raise ValueError(f"Unsupported AWS WAF API version: {api_version}")
        if config.scope not in {"REGIONAL", "CLOUDFRONT"}:
            raise ValueError("Select REGIONAL or CLOUDFRONT for the AWS WAF scope.")
        if not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d+", config.aws_region):
            raise ValueError("Enter an AWS region name, such as us-east-1.")
        self.scope = config.scope
        self.region = "us-east-1" if self.scope == "CLOUDFRONT" else config.aws_region
        suffix = "amazonaws.com.cn" if self.region.startswith("cn-") else "amazonaws.com"
        self.service = service
        self.url = f"https://{service.signing_name}.{self.region}.{suffix}/"
        self._credentials = credentials
        # WAF can throttle with HTTP 400, so one retry layer handles both HTTP statuses and AWS error codes.
        self.session = make_tracked_session(
            retry=Retry(total=0),
            capture=capture,
            redact_values=aws_redact_values(credentials),
        )

    def close(self) -> None:
        self.session.close()

    @retry_with_deadline(
        retry=retry_if_exception_type((AwsWafRetryableError, requests.ConnectionError, requests.Timeout)),
        stop=stop_after_attempt(5),
        wait=retry_wait,
        reraise=True,
    )
    def request(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        request = AWSRequest(
            method="POST",
            url=self.url,
            data=body,
            headers={
                "Content-Type": self.service.content_type,
                "X-Amz-Target": f"{self.service.target_prefix}.{operation}",
            },
        )
        sign_aws_request(request, self._credentials, self.service.signing_name, self.region)
        response = self.session.post(
            self.url, data=body, headers=dict(request.headers), timeout=60, allow_redirects=False
        )
        if response.status_code != 200:
            raise error_for_response(response)
        return response.json()

    def with_location(self, row: dict[str, Any]) -> dict[str, Any]:
        row["region"] = self.region
        row["scope"] = self.scope
        return row

    def get_resource(self, endpoint: str, summary: dict[str, Any]) -> dict[str, Any]:
        if endpoint == MANAGED_RULE_GROUPS:
            result = self.request(
                "DescribeManagedRuleGroup",
                {"Scope": self.scope, "VendorName": summary["VendorName"], "Name": summary["Name"]},
            )
            return self.with_location({**snake_keys(summary), **snake_keys(result)})
        waf_endpoint = AWS_WAF_ENDPOINTS[endpoint]
        result = self.request(
            waf_endpoint.get_operation, {"Scope": self.scope, "Id": summary["Id"], "Name": summary["Name"]}
        )
        return self.with_location(snake_keys(result[waf_endpoint.object_key]))

    def get_web_acl(self, summary: dict[str, Any]) -> dict[str, Any] | None:
        try:
            return self.request("GetWebACL", {"Scope": self.scope, "Id": summary["Id"], "Name": summary["Name"]})[
                "WebACL"
            ]
        except AwsWafError as error:
            if error.code != "WAFNonexistentItemException":
                raise
            return None

    def list_resources(self, web_acl_arn: str, resource_type: str) -> list[str]:
        try:
            result = self.request("ListResourcesForWebACL", {"WebACLArn": web_acl_arn, "ResourceType": resource_type})
        except AwsWafError as error:
            # Some resource types are not offered in every region, and AWS rejects them as invalid parameters.
            if error.code not in {"WAFNonexistentItemException", "WAFInvalidParameterException"}:
                raise
            return []
        return result.get("ResourceArns") or []

    def get_sampled_requests(
        self, web_acl_arn: str, metric_name: str, start: datetime, end: datetime, max_items: int
    ) -> dict[str, Any]:
        try:
            return self.request(
                "GetSampledRequests",
                {
                    "WebAclArn": web_acl_arn,
                    "RuleMetricName": metric_name,
                    "Scope": self.scope,
                    "TimeWindow": {"StartTime": start.timestamp(), "EndTime": end.timestamp()},
                    "MaxItems": max_items,
                },
            )
        except AwsWafError as error:
            if error.code != "WAFNonexistentItemException":
                raise
            return {}

    def get_rule_group(self, arn: str, shared: bool) -> dict[str, Any] | None:
        try:
            return self.request("GetRuleGroup", {"ARN": arn})["RuleGroup"]
        except AwsWafError as error:
            # A rule group shared from another account can refuse GetRuleGroup to the accounts that use it.
            if error.code != "WAFNonexistentItemException" and not (shared and error.code in ACCESS_DENIED_CODES):
                raise
            if error.code in ACCESS_DENIED_CODES:
                logger.warning("AWS WAF refused GetRuleGroup on a shared rule group, so its rules are skipped", arn=arn)
            return None

    def get_managed_keys(
        self, web_acl: dict[str, Any], rule_name: str, rule_group_rule_name: str | None
    ) -> dict[str, Any]:
        payload = {"Scope": self.scope, "WebACLName": web_acl["Name"], "WebACLId": web_acl["Id"], "RuleName": rule_name}
        if rule_group_rule_name:
            payload["RuleGroupRuleName"] = rule_group_rule_name
        try:
            return self.request("GetRateBasedStatementManagedKeys", payload)
        except AwsWafError as error:
            if error.code != "WAFNonexistentItemException":
                raise
            return {}

    def get_top_paths(
        self, web_acl_arn: str, start: datetime, end: datetime, limit: int, bots_per_path: int, marker: str | None
    ) -> dict[str, Any] | None:
        payload: dict[str, Any] = {
            "WebAclArn": web_acl_arn,
            "Scope": self.scope,
            "TimeWindow": {"StartTime": start.timestamp(), "EndTime": end.timestamp()},
            "Limit": limit,
            "NumberOfTopTrafficBotsPerPath": bots_per_path,
        }
        if marker:
            payload["NextMarker"] = marker
        try:
            return self.request("GetTopPathStatisticsByTraffic", payload)
        except AwsWafError as error:
            # The CloudFront pricing plan of a web ACL can exclude bot traffic statistics.
            if error.code not in {"WAFNonexistentItemException", "WAFFeatureNotIncludedInPricingPlanException"}:
                raise
            return None


def monetization_payload(start: datetime, end: datetime) -> dict[str, Any]:
    return {
        "Scope": "CLOUDFRONT",
        "TimeWindow": {"StartTime": start.timestamp(), "EndTime": end.timestamp()},
        "Currency": MONETIZATION_CURRENCY,
    }


def permission_message(table: str) -> str:
    *others, last = TABLE_PERMISSIONS[table]
    return f"Grant {', '.join(others)} and {last} for this table." if others else f"Grant {last} for this table."


def validate_credentials(
    config: AwsWafSourceConfig,
    credentials: Credentials,
    schema_name: str | None = None,
    api_version: str = WAF_API_VERSION,
) -> tuple[bool, str | None]:
    table = schema_name or "web_acls"
    if table not in TABLE_PERMISSIONS:
        return False, f"Unknown AWS WAF table: {schema_name}"
    try:
        # Tables with end-user headers, IP addresses or wallet addresses stay out of HTTP sample capture.
        client = AwsWafClient(config, credentials, api_version, capture=table not in NO_CAPTURE_TABLES)
    except ValueError as error:
        return False, str(error)
    try:
        if schema_name is None:
            client.request("ListWebACLs", {"Scope": client.scope, "Limit": 1})
        else:
            probe_table(client, config, credentials, table, api_version)
    except AwsWafError as error:
        if error.code in ACCESS_DENIED_CODES:
            if schema_name is None:
                return True, None
            return False, permission_message(table)
        if error.code in ERROR_MESSAGES:
            return False, ERROR_MESSAGES[error.code]
        status_message = probe_status_message("AWS WAF", error.status_code)
        if status_message:
            return False, status_message
        raise
    finally:
        client.close()
    return True, None


def sampled_metric_names(web_acl: dict[str, Any]) -> list[str]:
    rules = [
        *(web_acl.get("PreProcessFirewallManagerRuleGroups") or []),
        *(web_acl.get("Rules") or []),
        *(web_acl.get("PostProcessFirewallManagerRuleGroups") or []),
    ]
    names = [
        rule["VisibilityConfig"]["MetricName"]
        for rule in rules
        if rule.get("VisibilityConfig", {}).get("SampledRequestsEnabled")
    ]
    return list(dict.fromkeys(names))


def is_managed_key_rule(rule: dict[str, Any]) -> bool:
    statement = (rule.get("Statement") or {}).get("RateBasedStatement") or {}
    return statement.get("AggregateKeyType") in MANAGED_KEY_AGGREGATES


def arn_account(arn: str) -> str:
    parts = arn.split(":")
    return parts[4] if len(parts) > 4 else ""


def probe_managed_keys(client: AwsWafClient, summary: dict[str, Any]) -> None:
    web_acl = client.get_web_acl(summary)
    if web_acl is None:
        return
    rules = web_acl.get("Rules") or []
    references = [
        reference["ARN"]
        for rule in rules
        if (reference := (rule.get("Statement") or {}).get("RuleGroupReferenceStatement"))
    ]
    # Shared rule groups from another account can refuse GetRuleGroup, and the sync skips them.
    if own := next((arn for arn in references if arn_account(arn) == arn_account(web_acl["ARN"])), None):
        client.request("GetRuleGroup", {"ARN": own})
    rule_name = next((rule["Name"] for rule in rules if is_managed_key_rule(rule)), None)
    try:
        # With no rate-based rule to read, a missing rule still proves the permission.
        client.get_managed_keys(web_acl, rule_name or "posthog-permission-probe", None)
    except AwsWafError as error:
        if rule_name or error.code in ACCESS_DENIED_CODES:
            raise


def probe_table(
    client: AwsWafClient, config: AwsWafSourceConfig, credentials: Credentials, table: str, api_version: str
) -> None:
    if table == REQUEST_METRICS:
        metrics_client = AwsWafClient(config, credentials, api_version, CLOUDWATCH_SERVICE)
        try:
            metrics_client.request("ListMetrics", {"Namespace": METRICS_NAMESPACE})
        finally:
            metrics_client.close()
        return
    if table in MONETIZATION_TABLES:
        if client.scope != "CLOUDFRONT":
            return
        end = utc_now()
        payload = monetization_payload(end - timedelta(days=1), end)
        if table == SETTLEMENT_RECORDS:
            client.request("ListSettlementRecords", {**payload, "Limit": 1})
        else:
            client.request(
                "GetRevenueStatisticsTimeSeries",
                {**payload, "StatisticType": "DATE_HISTOGRAM", "Interval": "DAILY", "Limit": 1},
            )
        return
    list_call = LIST_CALLS.get(table, LIST_CALLS["web_acls"])
    summaries = client.request(list_call.operation, {"Scope": client.scope, "Limit": 1})[list_call.key]
    if not summaries:
        return
    if table == WEB_ACL_RESOURCES:
        if client.scope == "REGIONAL":
            client.list_resources(summaries[0]["ARN"], PROTECTED_RESOURCE_TYPES[0])
    elif table == SAMPLED_REQUESTS:
        web_acl = client.get_web_acl(summaries[0])
        if web_acl and (names := sampled_metric_names(web_acl)):
            end = utc_now()
            client.get_sampled_requests(web_acl["ARN"], names[0], end - SAMPLED_REQUESTS_WINDOW, end, 1)
    elif table == RATE_BASED_MANAGED_KEYS:
        probe_managed_keys(client, summaries[0])
    elif table == BOT_TRAFFIC_TOP_PATHS:
        today = utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            client.get_top_paths(
                summaries[0]["ARN"], today - timedelta(days=1), today, TOP_PATHS_LIMIT, TOP_BOTS_PER_PATH, None
            )
        except AwsWafError as error:
            # A web ACL younger than a day has no statistics yet. AWS checks permissions before the window.
            if error.code not in TOP_PATHS_WINDOW_ERRORS:
                raise
    else:
        client.get_resource(table, summaries[0])


def iter_web_acls(
    client: AwsWafClient,
    manager: "ResumableSourceManager[AwsWafResumeConfig]",
    rows_for_web_acl: Callable[[dict[str, Any]], Iterator[list[dict[str, Any]]]],
    buffer_per_web_acl: bool = False,
) -> Iterator[list[dict[str, Any]]]:
    """Yield the rows of every web ACL.

    The marker of the current page stays staged until the next page is read, so a resumed run reads that page again.
    With `buffer_per_web_acl`, each web ACL's rows are yielded together with a cursor past that web ACL, so a resumed
    full refresh does not append them twice.
    """
    state = manager.load_state() or AwsWafResumeConfig()
    marker = state.next_marker
    done = state.web_acl_done if buffer_per_web_acl else None
    while True:
        payload: dict[str, Any] = {"Scope": client.scope, "Limit": PAGE_SIZE}
        if marker:
            payload["NextMarker"] = marker
        result = client.request("ListWebACLs", payload)
        next_marker = result.get("NextMarker") or None
        if next_marker and next_marker == marker:
            raise ValueError("AWS WAF returned a repeated pagination marker.")
        manager.save_state(AwsWafResumeConfig(next_marker=marker, web_acl_done=done))
        web_acls = result["WebACLs"]
        ids = [web_acl["Id"] for web_acl in web_acls]
        # When the last written web ACL is gone, the whole page is read again rather than skipping one.
        for web_acl in web_acls[ids.index(done) + 1 if done in ids else 0 :]:
            if not buffer_per_web_acl:
                yield from rows_for_web_acl(web_acl)
                continue
            rows = [row for batch in rows_for_web_acl(web_acl) for row in batch]
            done = web_acl["Id"]
            manager.save_state(AwsWafResumeConfig(next_marker=marker, web_acl_done=done))
            if rows:
                yield rows
        manager.safe_point()
        if next_marker is None:
            return
        marker = next_marker
        done = None


def get_rows(
    config: AwsWafSourceConfig,
    credentials: Credentials,
    endpoint: str,
    manager: "ResumableSourceManager[AwsWafResumeConfig]",
    api_version: str,
) -> Iterator[list[dict[str, Any]]]:
    state = manager.load_state() or AwsWafResumeConfig()
    client = AwsWafClient(config, credentials, api_version)
    marker = state.next_marker
    list_call = LIST_CALLS[endpoint]
    try:
        while True:
            payload: dict[str, Any] = {"Scope": client.scope, "Limit": PAGE_SIZE}
            if marker:
                payload["NextMarker"] = marker
            result = client.request(list_call.operation, payload)
            rows = []
            for summary in result[list_call.key]:
                try:
                    rows.append(client.get_resource(endpoint, summary))
                except AwsWafError as error:
                    if error.code != "WAFNonexistentItemException":
                        raise
            next_marker = result.get("NextMarker") or None
            if next_marker and next_marker == marker:
                raise ValueError("AWS WAF returned a repeated pagination marker.")
            manager.save_state(AwsWafResumeConfig(next_marker=next_marker))
            if rows:
                yield rows
            manager.safe_point()
            if next_marker is None:
                break
            marker = next_marker
    finally:
        client.close()


def protected_resource_rows(
    client: AwsWafClient, manager: "ResumableSourceManager[AwsWafResumeConfig]", web_acl: dict[str, Any]
) -> Iterator[list[dict[str, Any]]]:
    for resource_type in PROTECTED_RESOURCE_TYPES:
        rows = [
            client.with_location(
                {
                    "web_acl_arn": web_acl["ARN"],
                    "web_acl_id": web_acl["Id"],
                    "web_acl_name": web_acl["Name"],
                    "resource_type": resource_type,
                    "resource_arn": resource_arn,
                }
            )
            for resource_arn in client.list_resources(web_acl["ARN"], resource_type)
        ]
        if rows:
            yield rows
        else:
            manager.safe_point()


def get_web_acl_resource_rows(
    config: AwsWafSourceConfig,
    credentials: Credentials,
    manager: "ResumableSourceManager[AwsWafResumeConfig]",
    api_version: str,
) -> Iterator[list[dict[str, Any]]]:
    client = AwsWafClient(config, credentials, api_version)
    try:
        # CloudFront distributions are listed by the CloudFront API, not by ListResourcesForWebACL.
        if client.scope != "REGIONAL":
            return
        yield from iter_web_acls(client, manager, lambda web_acl: protected_resource_rows(client, manager, web_acl))
    finally:
        client.close()


def sampled_request_row(
    client: AwsWafClient, web_acl: dict[str, Any], metric_name: str, sample: dict[str, Any], population_size: Any
) -> dict[str, Any]:
    request = dict(sample.get("Request") or {})
    request["Headers"] = [
        {**header, "Value": "[REDACTED]"} if str(header.get("Name", "")).lower() in REDACTED_HEADERS else header
        for header in request.get("Headers") or []
    ]
    sample = {**sample, "Request": request}
    digest = hashlib.sha256(
        json.dumps([web_acl["ARN"], metric_name, sample], sort_keys=True, default=str).encode()
    ).hexdigest()
    row = {
        "id": digest,
        "web_acl_arn": web_acl["ARN"],
        "web_acl_name": web_acl["Name"],
        "rule_metric_name": metric_name,
        **snake_keys(request),
        **snake_keys({key: value for key, value in sample.items() if key != "Request"}),
        "population_size": population_size,
    }
    row["timestamp"] = from_epoch(sample.get("Timestamp"))
    return client.with_location(row)


def sampled_rows_for_web_acl(
    client: AwsWafClient,
    manager: "ResumableSourceManager[AwsWafResumeConfig]",
    summary: dict[str, Any],
    start: datetime,
    end: datetime,
) -> Iterator[list[dict[str, Any]]]:
    web_acl = client.get_web_acl(summary)
    manager.safe_point()
    if web_acl is None:
        return
    for metric_name in sampled_metric_names(web_acl):
        window_start = start
        while window_start < end:
            result = client.get_sampled_requests(
                web_acl["ARN"], metric_name, window_start, end, SAMPLED_REQUESTS_MAX_ITEMS
            )
            rows = [
                sampled_request_row(client, web_acl, metric_name, sample, result.get("PopulationSize"))
                for sample in result.get("SampledRequests") or []
            ]
            if rows:
                yield rows
            else:
                manager.safe_point()
            # AWS ends the returned window early when the rule saw 5,000 requests before the requested end.
            returned_end = from_epoch((result.get("TimeWindow") or {}).get("EndTime"))
            if returned_end is None or returned_end <= window_start or returned_end >= end:
                break
            window_start = returned_end


def get_sampled_request_rows(
    config: AwsWafSourceConfig,
    credentials: Credentials,
    manager: "ResumableSourceManager[AwsWafResumeConfig]",
    api_version: str,
    last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    end = utc_now()
    start = end - SAMPLED_REQUESTS_WINDOW
    watermark = parse_datetime_value(last_value)
    if watermark and watermark > start:
        start = watermark
    if start >= end:
        return
    client = AwsWafClient(config, credentials, api_version, capture=False)
    try:
        yield from iter_web_acls(
            client, manager, lambda summary: sampled_rows_for_web_acl(client, manager, summary, start, end)
        )
    finally:
        client.close()


def metric_id(metric: dict[str, Any]) -> str:
    dimensions = sorted(f"{dimension['Name']}={dimension['Value']}" for dimension in metric.get("Dimensions") or [])
    return "|".join([metric["MetricName"], *dimensions])


def get_request_metric_rows(
    config: AwsWafSourceConfig,
    credentials: Credentials,
    manager: "ResumableSourceManager[AwsWafResumeConfig]",
    api_version: str,
    last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    end = utc_now()
    start = max(parse_datetime_value(last_value) or end - METRICS_HISTORY, end - METRICS_HISTORY)
    start = start.replace(minute=0, second=0, microsecond=0)
    client = AwsWafClient(config, credentials, api_version, CLOUDWATCH_SERVICE)
    try:
        metrics: list[dict[str, Any]] = []
        list_payload: dict[str, Any] = {"Namespace": METRICS_NAMESPACE}
        if client.scope == "REGIONAL":
            list_payload["Dimensions"] = [{"Name": "Region", "Value": client.region}]
        while True:
            result = client.request("ListMetrics", list_payload)
            for metric in result.get("Metrics") or []:
                dimension_names = {dimension["Name"] for dimension in metric.get("Dimensions") or []}
                # CloudFront metrics have no Region dimension, regional metrics always have one.
                if (client.scope == "REGIONAL") == ("Region" in dimension_names):
                    metrics.append(metric)
            manager.safe_point()
            next_token = result.get("NextToken")
            if not next_token:
                break
            list_payload["NextToken"] = next_token

        for offset in range(0, len(metrics), METRICS_PER_REQUEST):
            batch = {f"m{index}": metric for index, metric in enumerate(metrics[offset : offset + METRICS_PER_REQUEST])}
            payload: dict[str, Any] = {
                "MetricDataQueries": [
                    {
                        "Id": query_id,
                        "MetricStat": {"Metric": metric, "Period": METRICS_PERIOD_SECONDS, "Stat": "Sum"},
                        "ReturnData": True,
                    }
                    for query_id, metric in batch.items()
                ],
                "StartTime": start.timestamp(),
                "EndTime": end.timestamp(),
                "ScanBy": "TimestampAscending",
            }
            while True:
                result = client.request("GetMetricData", payload)
                rows = []
                for data in result.get("MetricDataResults") or []:
                    metric = batch[data["Id"]]
                    # A failed series still returns HTTP 200, and skipping it would let the watermark pass its gap.
                    if data.get("StatusCode") not in (None, "Complete", "PartialData"):
                        raise AwsWafRetryableError(
                            str(data["StatusCode"]), f"CloudWatch could not return {metric_id(metric)}."
                        )
                    dimensions = {dimension["Name"]: dimension["Value"] for dimension in metric.get("Dimensions") or []}
                    for timestamp, value in zip(data.get("Timestamps") or [], data.get("Values") or []):
                        rows.append(
                            client.with_location(
                                {
                                    "metric_id": metric_id(metric),
                                    "metric_name": metric["MetricName"],
                                    "dimensions": dimensions,
                                    "web_acl": dimensions.get("WebACL"),
                                    "rule": dimensions.get("Rule"),
                                    "timestamp": from_epoch(timestamp),
                                    "value": value,
                                }
                            )
                        )
                if rows:
                    yield rows
                else:
                    manager.safe_point()
                next_token = result.get("NextToken")
                if not next_token:
                    break
                payload["NextToken"] = next_token
    finally:
        client.close()


def managed_key_rows_for_web_acl(
    client: AwsWafClient,
    manager: "ResumableSourceManager[AwsWafResumeConfig]",
    summary: dict[str, Any],
    rule_groups: dict[str, dict[str, Any] | None],
) -> Iterator[list[dict[str, Any]]]:
    web_acl = client.get_web_acl(summary)
    manager.safe_point()
    if web_acl is None:
        return
    # A rate-based rule in a rule group is addressed by the name of the web ACL rule that references the group.
    targets: list[tuple[str, str | None]] = []
    for rule in web_acl.get("Rules") or []:
        if is_managed_key_rule(rule):
            targets.append((rule["Name"], None))
            continue
        reference = (rule.get("Statement") or {}).get("RuleGroupReferenceStatement")
        if not reference:
            continue
        arn = reference["ARN"]
        if arn not in rule_groups:
            rule_groups[arn] = client.get_rule_group(arn, shared=arn_account(arn) != arn_account(web_acl["ARN"]))
            manager.safe_point()
        group = rule_groups[arn] or {}
        targets.extend(
            (inner["Name"], rule["Name"]) for inner in group.get("Rules") or [] if is_managed_key_rule(inner)
        )

    for rule_name, rule_group_rule_name in targets:
        result = client.get_managed_keys(web_acl, rule_name, rule_group_rule_name)
        rows = [
            client.with_location(
                {
                    "id": "|".join([web_acl["ARN"], rule_group_rule_name or "", rule_name, address]),
                    "web_acl_arn": web_acl["ARN"],
                    "web_acl_id": web_acl["Id"],
                    "web_acl_name": web_acl["Name"],
                    "rule_group_rule_name": rule_group_rule_name,
                    "rule_name": rule_name,
                    "ip_address_version": key_set.get("IPAddressVersion"),
                    "address": address,
                }
            )
            for key_set in (result.get("ManagedKeysIPV4"), result.get("ManagedKeysIPV6"))
            if key_set
            for address in key_set.get("Addresses") or []
        ]
        if rows:
            yield rows
        # The staged cursor does not cover the buffered rows of this web ACL, so a hand-off here loses nothing.
        manager.safe_point()


def get_managed_key_rows(
    config: AwsWafSourceConfig,
    credentials: Credentials,
    manager: "ResumableSourceManager[AwsWafResumeConfig]",
    api_version: str,
) -> Iterator[list[dict[str, Any]]]:
    client = AwsWafClient(config, credentials, api_version, capture=False)
    rule_groups: dict[str, dict[str, Any] | None] = {}
    try:
        yield from iter_web_acls(
            client,
            manager,
            lambda summary: managed_key_rows_for_web_acl(client, manager, summary, rule_groups),
            buffer_per_web_acl=True,
        )
    finally:
        client.close()


def top_path_rows_for_web_acl(
    client: AwsWafClient,
    manager: "ResumableSourceManager[AwsWafResumeConfig]",
    web_acl: dict[str, Any],
    days: list[datetime],
) -> Iterator[list[dict[str, Any]]]:
    answered = refused = False
    for day in days:
        marker: str | None = None
        while True:
            try:
                result = client.get_top_paths(
                    web_acl["ARN"], day, day + timedelta(days=1), TOP_PATHS_LIMIT, TOP_BOTS_PER_PATH, marker
                )
            except AwsWafError as error:
                # Only the oldest days can fall outside the retention of a web ACL, or before it existed.
                if error.code not in TOP_PATHS_WINDOW_ERRORS or answered:
                    raise
                refused = True
                manager.safe_point()
                break
            if result is None:
                manager.safe_point()
                return
            answered = True
            rows = [
                client.with_location(
                    {
                        "web_acl_arn": web_acl["ARN"],
                        "web_acl_id": web_acl["Id"],
                        "web_acl_name": web_acl["Name"],
                        "date": day,
                        **snake_keys(statistic),
                        "total_request_count": result.get("TotalRequestCount"),
                    }
                )
                for statistic in result.get("PathStatistics") or []
            ]
            if rows:
                yield rows
            else:
                manager.safe_point()
            next_marker = result.get("NextMarker") or None
            if next_marker and next_marker == marker:
                raise ValueError("AWS WAF returned a repeated pagination marker.")
            if next_marker is None:
                break
            marker = next_marker
    if refused and not answered:
        logger.warning("AWS WAF refused every top-paths day of a web ACL", web_acl_arn=web_acl["ARN"])


def get_top_path_rows(
    config: AwsWafSourceConfig,
    credentials: Credentials,
    manager: "ResumableSourceManager[AwsWafResumeConfig]",
    api_version: str,
    last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    today = utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
    earliest = today - timedelta(days=TOP_PATHS_HISTORY_DAYS)
    start = resolve_incremental_start(True, last_value, default=earliest, now=today)
    start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    if last_value is not None:
        # The newest stored day is complete, so the read continues with the day after it.
        start += timedelta(days=1)
    start = max(start, earliest)
    # Only complete UTC days are read, so a day's counts do not change after it is stored.
    days = [start + timedelta(days=offset) for offset in range((today - start).days)]
    if not days:
        return
    client = AwsWafClient(config, credentials, api_version)
    try:
        yield from iter_web_acls(
            client, manager, lambda web_acl: top_path_rows_for_web_acl(client, manager, web_acl, days)
        )
    finally:
        client.close()


def monetization_start(last_value: Any, resumed_from: float | None, end: datetime) -> datetime:
    earliest = end - MONETIZATION_HISTORY
    start = resolve_incremental_start(True, last_value, default=MONETIZATION_HISTORY, floor=earliest, now=end)
    resumed = from_epoch(resumed_from)
    return max(start, resumed) if resumed else start


def settlement_row(client: AwsWafClient, record: dict[str, Any]) -> dict[str, Any]:
    # Status and transaction id change when a pending payment settles, so they stay out of the key.
    keys = ["WebAclArn", "RequestId", "RequestTimestamp", "PayerAddress", "ContentPath", "Amount"]
    if not record.get("RequestId"):
        # Only Timestamp, Status and Amount are required, so the settlement time tells apart records with no request.
        keys.append("Timestamp")
    identity = [record.get(key) for key in keys]
    row = {
        "id": hashlib.sha256(json.dumps(identity, default=str).encode()).hexdigest(),
        **snake_keys(record),
    }
    row["timestamp"] = from_epoch(record.get("Timestamp"))
    row["request_timestamp"] = from_epoch(record.get("RequestTimestamp"))
    return client.with_location(row)


def revenue_row(client: AwsWafClient, point: dict[str, Any]) -> dict[str, Any]:
    date = from_epoch(point.get("Date"))
    row = {
        "id": "|".join(
            [
                date.isoformat() if date else "",
                *(str(point.get(key) or "") for key in ("Category", "Intent", "GroupByValue")),
            ]
        ),
        **snake_keys(point),
    }
    row["date"] = date
    return client.with_location(row)


def get_monetization_rows(
    config: AwsWafSourceConfig,
    credentials: Credentials,
    endpoint: str,
    manager: "ResumableSourceManager[AwsWafResumeConfig]",
    api_version: str,
    last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    settlements = endpoint == SETTLEMENT_RECORDS
    client = AwsWafClient(config, credentials, api_version, capture=endpoint not in NO_CAPTURE_TABLES)
    try:
        if client.scope != "CLOUDFRONT":
            return
        state = manager.load_state() or AwsWafResumeConfig()
        last_timestamp = state.last_timestamp if settlements else None
        boundary_ids = list(state.boundary_ids or []) if settlements else []
        resumed_ids = set(boundary_ids)
        resumed_at = last_timestamp
        end = utc_now()
        start = monetization_start(last_value, last_timestamp, end)
        if not settlements:
            # Hourly points cover clock hours, so a start inside an hour would store that hour partly.
            start = start.replace(minute=0, second=0, microsecond=0)
        if start >= end:
            return
        payload = monetization_payload(start, end)
        build: Callable[[AwsWafClient, dict[str, Any]], dict[str, Any]]
        if settlements:
            operation, key, build = "ListSettlementRecords", "Settlements", settlement_row
            payload.update(SortBy="TIMESTAMP", SortOrder="ASC", Limit=SETTLEMENT_PAGE_SIZE)
        else:
            operation, key, build = "GetRevenueStatisticsTimeSeries", "DataPoints", revenue_row
            payload.update(StatisticType="DATE_HISTOGRAM", Interval=REVENUE_INTERVAL, Limit=REVENUE_PAGE_SIZE)
        marker: str | None = None
        while True:
            result = client.request(operation, payload)
            items = result.get(key) or []
            built = [(item.get("Timestamp"), build(client, item)) for item in items]
            # A resumed run starts at its newest timestamp, so it skips the settlements it already yielded there.
            rows = [row for timestamp, row in built if timestamp != resumed_at or row["id"] not in resumed_ids]
            timestamps = [timestamp for timestamp, _ in built if isinstance(timestamp, int | float)]
            if settlements and timestamps:
                newest = max([*timestamps, last_timestamp or 0])
                at_newest = [row["id"] for timestamp, row in built if timestamp == newest]
                boundary_ids = sorted({*at_newest, *(boundary_ids if newest == last_timestamp else [])})
                last_timestamp = newest
                manager.save_state(AwsWafResumeConfig(last_timestamp=last_timestamp, boundary_ids=boundary_ids))
            if rows:
                yield rows
            else:
                manager.safe_point()
            next_marker = result.get("NextMarker") or None
            if next_marker and next_marker == marker:
                raise ValueError("AWS WAF returned a repeated pagination marker.")
            if next_marker is None:
                return
            marker = payload["NextMarker"] = next_marker
    finally:
        client.close()


def iter_rows(
    config: AwsWafSourceConfig,
    credentials: Credentials,
    endpoint: str,
    manager: "ResumableSourceManager[AwsWafResumeConfig]",
    api_version: str,
    incremental_last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    if endpoint == WEB_ACL_RESOURCES:
        return get_web_acl_resource_rows(config, credentials, manager, api_version)
    if endpoint == SAMPLED_REQUESTS:
        return get_sampled_request_rows(config, credentials, manager, api_version, incremental_last_value)
    if endpoint == REQUEST_METRICS:
        return get_request_metric_rows(config, credentials, manager, api_version, incremental_last_value)
    if endpoint == RATE_BASED_MANAGED_KEYS:
        return get_managed_key_rows(config, credentials, manager, api_version)
    if endpoint == BOT_TRAFFIC_TOP_PATHS:
        return get_top_path_rows(config, credentials, manager, api_version, incremental_last_value)
    if endpoint in MONETIZATION_TABLES:
        return get_monetization_rows(config, credentials, endpoint, manager, api_version, incremental_last_value)
    return get_rows(config, credentials, endpoint, manager, api_version)


def aws_waf_source(
    config: AwsWafSourceConfig,
    credentials: Credentials,
    endpoint: str,
    manager: "ResumableSourceManager[AwsWafResumeConfig]",
    api_version: str = WAF_API_VERSION,
    incremental_last_value: Any = None,
) -> SourceResponse:
    if endpoint not in PRIMARY_KEYS:
        raise ValueError(f"Unknown AWS WAF table: {endpoint}")
    return SourceResponse(
        name=endpoint,
        items=lambda: iter_rows(config, credentials, endpoint, manager, api_version, incremental_last_value),
        primary_keys=PRIMARY_KEYS[endpoint],
        sort_mode=None,
        on_complete=manager.clear_state,
    )
