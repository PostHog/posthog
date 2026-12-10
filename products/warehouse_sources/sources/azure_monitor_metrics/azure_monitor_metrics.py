import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, Optional
from urllib.parse import urlparse

import requests
from structlog.types import FilteringBoundLogger

from products.warehouse_sources.sources.azure_monitor_metrics.settings import (
    AGGREGATIONS,
    HISTORY_LOOKBACK,
    MANAGEMENT_BASE_URL,
    MANAGEMENT_HOST,
    MAX_METRICS_PER_REQUEST,
    METRIC_DEFINITIONS,
    METRICS,
    METRICS_API_VERSION,
    PRIMARY_KEYS,
    RESOURCES,
    RESOURCES_API_VERSION,
    RETENTION,
    TIME_GRAIN,
    TIME_GRAIN_DELTA,
    TOKEN_SCOPE,
    TOKEN_URL_TEMPLATE,
    WINDOW,
)
from products.warehouse_sources.sources.sdk import (
    OAuth2Auth,
    OAuth2AuthRequestError,
    ResumableSourceManager,
    SourceResponse,
    camel_to_snake,
    format_datetime,
    frozen,
    make_tracked_session,
    parse_datetime_value,
    raise_for_retryable_status,
    raise_for_status_redacted,
    resolve_incremental_start,
    strip_oauth2_permanent_marker,
)

REQUEST_TIMEOUT = (10.0, 120.0)
VALIDATE_TIMEOUT = 20.0
VENDOR = "Azure Monitor"

_GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_RESOURCE_GROUP_RE = re.compile(r"/resourcegroups/([^/]+)", re.IGNORECASE)
_SKIPPED_STATUSES = (400, 404)


class AzureMonitorMetricsConfigurationError(Exception):
    pass


@frozen
class AzureMonitorMetricsResumeConfig:
    next_link: Optional[str] = None
    resource_id: Optional[str] = None
    step: int = -1
    window_start: Optional[str] = None
    window_end: Optional[str] = None


@frozen
class MetricBatch:
    namespace: str
    aggregations: tuple[str, ...]
    names: tuple[str, ...]


def validate_identifiers(tenant_id: str, subscription_id: str) -> None:
    if not _TENANT_RE.match(tenant_id.strip()):
        raise AzureMonitorMetricsConfigurationError(
            "The directory (tenant) ID must be a tenant GUID or domain, with no slashes or spaces."
        )
    if not _GUID_RE.match(subscription_id.strip()):
        raise AzureMonitorMetricsConfigurationError("The subscription ID must be a GUID.")


def parse_resource_types(value: Optional[str]) -> frozenset[str]:
    if not value:
        return frozenset()
    return frozenset(part.strip().lower() for part in value.split(",") if part.strip())


class AzureMonitorMetricsClient:
    def __init__(self, tenant_id: str, client_id: str, client_secret: str) -> None:
        self._auth = OAuth2Auth(
            token_url=TOKEN_URL_TEMPLATE.format(tenant_id=tenant_id.strip()),
            client_id=client_id.strip(),
            client_secret=client_secret,
            grant_type="client_credentials",
            scopes=TOKEN_SCOPE,
        )
        self._session = make_tracked_session(redact_values=(client_secret,), allow_redirects=False)

    def get(
        self, url: str, params: Optional[dict[str, str]] = None, timeout: Any = REQUEST_TIMEOUT
    ) -> requests.Response:
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname != MANAGEMENT_HOST:
            raise ValueError("Azure returned a link outside management.azure.com")
        return self._session.get(url, params=params, auth=self._auth, timeout=timeout, allow_redirects=False)

    def get_json(self, url: str, params: Optional[dict[str, str]] = None) -> Any:
        response = self.get(url, params)
        raise_for_retryable_status(response, vendor=VENDOR)
        raise_for_status_redacted(response)
        return response.json()


def _resources_url(subscription_id: str) -> str:
    return f"{MANAGEMENT_BASE_URL}/subscriptions/{subscription_id.strip()}/resources"


def _resources_params() -> dict[str, str]:
    return {"api-version": RESOURCES_API_VERSION, "$expand": "createdTime,changedTime,provisioningState"}


def resource_row(item: dict[str, Any]) -> dict[str, Any]:
    row = {camel_to_snake(key): value for key, value in item.items()}
    match = _RESOURCE_GROUP_RE.search(item.get("id") or "")
    row["resource_group"] = match.group(1) if match else None
    return row


def definition_row(resource_id: str, definition: dict[str, Any]) -> dict[str, Any]:
    name = definition.get("name") or {}
    return {
        "resource_id": resource_id,
        "namespace": definition.get("namespace") or "",
        "name": name.get("value"),
        "display_name": name.get("localizedValue"),
        "display_description": definition.get("displayDescription"),
        "category": definition.get("category"),
        "metric_class": definition.get("metricClass"),
        "unit": definition.get("unit"),
        "primary_aggregation_type": definition.get("primaryAggregationType"),
        "supported_aggregation_types": definition.get("supportedAggregationTypes"),
        "metric_availabilities": definition.get("metricAvailabilities"),
        "dimensions": [d.get("value") for d in definition.get("dimensions") or [] if isinstance(d, dict)],
        "is_dimension_required": definition.get("isDimensionRequired"),
    }


def build_metric_batches(definitions: list[dict[str, Any]], logger: FilteringBoundLogger) -> list[MetricBatch]:
    grouped: dict[tuple[str, tuple[str, ...]], list[str]] = {}
    for definition in definitions:
        name = (definition.get("name") or {}).get("value")
        if not name:
            continue
        if definition.get("isDimensionRequired"):
            logger.info(f"{VENDOR}: skipping metric {name}, it can only be read split by a dimension")
            continue
        # The API separates metric names with commas and documents no escape.
        if "," in name:
            logger.warning(f"{VENDOR}: skipping metric {name}, its name contains a comma")
            continue
        supported = {str(a).lower() for a in definition.get("supportedAggregationTypes") or []}
        primary = definition.get("primaryAggregationType")
        if primary:
            supported.add(str(primary).lower())
        aggregations = tuple(a for a in AGGREGATIONS if a.lower() in supported)
        if not aggregations:
            continue
        grouped.setdefault((definition.get("namespace") or "", aggregations), []).append(name)

    batches: list[MetricBatch] = []
    for (namespace, aggregations), names in sorted(grouped.items()):
        unique = sorted(set(names))
        for i in range(0, len(unique), MAX_METRICS_PER_REQUEST):
            batches.append(
                MetricBatch(
                    namespace=namespace,
                    aggregations=aggregations,
                    names=tuple(unique[i : i + MAX_METRICS_PER_REQUEST]),
                )
            )
    return batches


def metric_rows(
    resource: dict[str, Any], payload: dict[str, Any], logger: FilteringBoundLogger
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for metric in payload.get("value") or []:
        name = metric.get("name") or {}
        error_code = metric.get("errorCode")
        if error_code and error_code != "Success":
            logger.warning(
                f"{VENDOR}: metric {name.get('value')} on {resource['id']} failed with {error_code}: "
                f"{metric.get('errorMessage')}"
            )
            continue
        for series in metric.get("timeseries") or []:
            for point in series.get("data") or []:
                values = {key: point.get(key) for key in ("average", "minimum", "maximum", "total", "count")}
                if all(value is None for value in values.values()):
                    continue
                rows.append(
                    {
                        "resource_id": resource["id"],
                        "resource_type": resource.get("type"),
                        "namespace": payload.get("namespace") or "",
                        "name": name.get("value"),
                        "display_name": name.get("localizedValue"),
                        "unit": metric.get("unit"),
                        "interval": payload.get("interval"),
                        "timestamp": parse_datetime_value(point.get("timeStamp")),
                        **values,
                    }
                )
    return rows


def _floor_to_grain(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def metric_windows(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    windows: list[tuple[datetime, datetime]] = []
    cursor = _floor_to_grain(start)
    while cursor < end:
        window_end = min(cursor + WINDOW, end)
        windows.append((cursor, window_end))
        cursor = window_end
    return windows


class _Extractor:
    def __init__(
        self,
        client: AzureMonitorMetricsClient,
        subscription_id: str,
        resource_types: frozenset[str],
        manager: ResumableSourceManager[AzureMonitorMetricsResumeConfig],
        logger: FilteringBoundLogger,
    ) -> None:
        self.client = client
        self.subscription_id = subscription_id
        self.resource_types = resource_types
        self.manager = manager
        self.logger = logger
        self.resume = manager.load_state() if manager.can_resume() else None

    def _wanted(self, item: dict[str, Any]) -> bool:
        return not self.resource_types or str(item.get("type") or "").lower() in self.resource_types

    def resource_pages(self) -> Iterator[list[dict[str, Any]]]:
        url = (self.resume.next_link if self.resume else None) or _resources_url(self.subscription_id)
        params: Optional[dict[str, str]] = None if self.resume and self.resume.next_link else _resources_params()
        while True:
            payload = self.client.get_json(url, params)
            next_link = payload.get("nextLink") or None
            rows = [resource_row(item) for item in payload.get("value") or [] if self._wanted(item)]
            if next_link:
                self.manager.save_state(AzureMonitorMetricsResumeConfig(next_link=next_link))
            if rows:
                yield rows
            elif next_link:
                self.manager.safe_point()
            if not next_link:
                return
            url, params = next_link, None

    def _fan_out_resources(self) -> list[dict[str, Any]]:
        resources: list[dict[str, Any]] = []
        url = _resources_url(self.subscription_id)
        params: Optional[dict[str, str]] = _resources_params()
        while True:
            payload = self.client.get_json(url, params)
            resources.extend(item for item in payload.get("value") or [] if item.get("id") and self._wanted(item))
            next_link = payload.get("nextLink")
            if not next_link:
                break
            self.manager.safe_point()
            url, params = next_link, None
        resources.sort(key=lambda item: item["id"].lower())
        resume_id = (self.resume.resource_id or "").lower() if self.resume else ""
        return [item for item in resources if item["id"].lower() >= resume_id]

    def _definitions(self, resource_id: str) -> list[dict[str, Any]]:
        response = self.client.get(
            f"{MANAGEMENT_BASE_URL}{resource_id}/providers/Microsoft.Insights/metricDefinitions",
            {"api-version": METRICS_API_VERSION},
        )
        if response.status_code in _SKIPPED_STATUSES:
            self.logger.info(f"{VENDOR}: no metric definitions for {resource_id} (HTTP {response.status_code})")
            return []
        raise_for_retryable_status(response, vendor=VENDOR)
        raise_for_status_redacted(response)
        return [d for d in response.json().get("value") or [] if isinstance(d, dict)]

    def _skip_step(self, resource_id: str) -> int:
        if self.resume and self.resume.resource_id and self.resume.resource_id.lower() == resource_id.lower():
            return self.resume.step
        return -1

    def definition_pages(self) -> Iterator[list[dict[str, Any]]]:
        for resource in self._fan_out_resources():
            if self._skip_step(resource["id"]) >= 0:
                continue
            rows = [definition_row(resource["id"], d) for d in self._definitions(resource["id"])]
            self.manager.save_state(AzureMonitorMetricsResumeConfig(resource_id=resource["id"], step=0))
            if rows:
                yield rows
            else:
                self.manager.safe_point()

    def metric_pages(self, start: datetime, end: datetime) -> Iterator[list[dict[str, Any]]]:
        if self.resume and self.resume.window_start and self.resume.window_end:
            start = datetime.fromisoformat(self.resume.window_start)
            end = datetime.fromisoformat(self.resume.window_end)
        windows = metric_windows(start, end)
        if not windows:
            return
        window_bounds = {"window_start": start.isoformat(), "window_end": end.isoformat()}

        for resource in self._fan_out_resources():
            resource_id = resource["id"]
            skip = self._skip_step(resource_id)
            definitions = self._definitions(resource_id)
            batches = build_metric_batches(definitions, self.logger)
            if not batches:
                self.manager.safe_point()
                continue
            step = -1
            for window_start, window_end in windows:
                for batch in batches:
                    step += 1
                    if step <= skip:
                        continue
                    rows = self._metric_batch(resource, batch, window_start, window_end)
                    self.manager.save_state(
                        AzureMonitorMetricsResumeConfig(resource_id=resource_id, step=step, **window_bounds)
                    )
                    if rows:
                        yield rows
                    else:
                        self.manager.safe_point()

    def _metric_batch(
        self, resource: dict[str, Any], batch: MetricBatch, start: datetime, end: datetime
    ) -> list[dict[str, Any]]:
        params = {
            "api-version": METRICS_API_VERSION,
            "timespan": f"{format_datetime(start, 'iso_z')}/{format_datetime(end, 'iso_z')}",
            "interval": TIME_GRAIN,
            "metricnames": ",".join(batch.names),
            "aggregation": ",".join(batch.aggregations),
            "AutoAdjustTimegrain": "true",
        }
        if batch.namespace:
            params["metricnamespace"] = batch.namespace
        response = self.client.get(
            f"{MANAGEMENT_BASE_URL}{resource['id']}/providers/Microsoft.Insights/metrics", params
        )
        if response.status_code in _SKIPPED_STATUSES:
            self.logger.warning(
                f"{VENDOR}: metrics request for {resource['id']} ({batch.namespace}) returned HTTP "
                f"{response.status_code}, skipping it"
            )
            return []
        raise_for_retryable_status(response, vendor=VENDOR)
        raise_for_status_redacted(response)
        return metric_rows(resource, response.json(), self.logger)


def azure_monitor_metrics_source(
    tenant_id: str,
    client_id: str,
    client_secret: str,
    subscription_id: str,
    resource_types: Optional[str],
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[AzureMonitorMetricsResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    history_start: Optional[datetime] = None,
    now: Optional[datetime] = None,
) -> SourceResponse:
    validate_identifiers(tenant_id, subscription_id)
    extractor = _Extractor(
        AzureMonitorMetricsClient(tenant_id, client_id, client_secret),
        subscription_id.strip(),
        parse_resource_types(resource_types),
        resumable_source_manager,
        logger,
    )

    if endpoint == RESOURCES:
        return SourceResponse(name=endpoint, items=extractor.resource_pages, primary_keys=PRIMARY_KEYS[endpoint])
    if endpoint == METRIC_DEFINITIONS:
        return SourceResponse(name=endpoint, items=extractor.definition_pages, primary_keys=PRIMARY_KEYS[endpoint])
    if endpoint != METRICS:
        raise ValueError(f"Unknown Azure Monitor metrics endpoint: {endpoint}")

    current = now or datetime.now(UTC)
    start = resolve_incremental_start(
        should_use_incremental_field,
        db_incremental_field_last_value,
        default=history_start or current - HISTORY_LOOKBACK,
        floor=current - RETENTION + TIME_GRAIN_DELTA,
        now=current,
    )
    end = _floor_to_grain(current)

    return SourceResponse(
        name=endpoint,
        items=lambda: extractor.metric_pages(start, end),
        primary_keys=PRIMARY_KEYS[endpoint],
        partition_mode="datetime",
        partition_format="week",
        partition_keys=["timestamp"],
    )


def validate_credentials(
    tenant_id: str, client_id: str, client_secret: str, subscription_id: str
) -> tuple[bool, str | None]:
    try:
        validate_identifiers(tenant_id, subscription_id)
        client = AzureMonitorMetricsClient(tenant_id, client_id, client_secret)
        response = client.get(
            _resources_url(subscription_id), {"api-version": RESOURCES_API_VERSION, "$top": "1"}, VALIDATE_TIMEOUT
        )
    except AzureMonitorMetricsConfigurationError as e:
        return False, str(e)
    except OAuth2AuthRequestError as e:
        return False, f"Microsoft Entra ID rejected the token request: {strip_oauth2_permanent_marker(str(e))}"
    except requests.RequestException:
        return False, "Could not reach Azure. Check the directory (tenant) ID and try again."

    if response.status_code == 200:
        return True, None
    if response.status_code in (401, 403):
        return (
            False,
            "Azure denied access to the subscription. Give the app's service principal the Monitoring Reader "
            "role on the subscription, then try again.",
        )
    if response.status_code == 404:
        return False, "Azure could not find this subscription. Check the subscription ID."
    return False, f"Azure returned HTTP {response.status_code}"
