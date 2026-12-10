from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from products.warehouse_sources.sources.azure_monitor_metrics._config import AzureMonitorMetricsSourceConfig
from products.warehouse_sources.sources.azure_monitor_metrics.azure_monitor_metrics import (
    AzureMonitorMetricsResumeConfig,
    validate_credentials,
)
from products.warehouse_sources.sources.azure_monitor_metrics.source import AzureMonitorMetricsSource
from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    scripted_network,
)

TENANT = "contoso.onmicrosoft.com"
SUBSCRIPTION = "11111111-2222-3333-4444-555555555555"
TOKEN_PATH = f"/{TENANT}/oauth2/v2.0/token"
RESOURCES_PATH = f"/subscriptions/{SUBSCRIPTION}/resources"
WEB_APP = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/web-rg/providers/Microsoft.Web/sites/shop"
DATABASE = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/data-rg/providers/Microsoft.Sql/servers/s1/databases/db1"
VNET = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/net-rg/providers/Microsoft.Network/virtualNetworks/vnet"


def _driver(resource_types: str | None = None) -> SourceDriver:
    return SourceDriver(
        AzureMonitorMetricsSource(),
        AzureMonitorMetricsSourceConfig(
            tenant_id=TENANT,
            client_id="client-id",
            client_secret="client-secret",
            subscription_id=SUBSCRIPTION,
            resource_types=resource_types,
        ),
    )


def _resource(resource_id: str, resource_type: str) -> dict[str, Any]:
    return {"id": resource_id, "name": resource_id.rsplit("/", 1)[-1], "type": resource_type, "location": "westeurope"}


def _definition(
    name: str, namespace: str, aggregations: list[str], primary: str = "Average", **extra: Any
) -> dict[str, Any]:
    return {
        "name": {"value": name, "localizedValue": name.title()},
        "namespace": namespace,
        "unit": "Count",
        "primaryAggregationType": primary,
        "supportedAggregationTypes": aggregations,
        "metricAvailabilities": [{"timeGrain": "PT1M", "retention": "P93D"}],
        "dimensions": [{"value": "Instance", "localizedValue": "Instance"}],
        "isDimensionRequired": False,
        **extra,
    }


def _metric(name: str, points: list[dict[str, Any]], error_code: str = "Success") -> dict[str, Any]:
    return {
        "name": {"value": name, "localizedValue": name.title()},
        "unit": "Count",
        "errorCode": error_code,
        "timeseries": [{"metadatavalues": [], "data": points}],
    }


class _Azure:
    """Answers the Entra token exchange, the resource listing and the per-resource Monitor calls."""

    def __init__(
        self,
        resource_pages: list[dict[str, Any]],
        definitions: dict[str, ScriptedResponse] | None = None,
        metrics: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.resource_pages = list(resource_pages)
        self.definitions = definitions or {}
        self.metrics = metrics or {}

    def __call__(self, request: RecordedRequest) -> ScriptedResponse:
        if request.path == TOKEN_PATH:
            return ScriptedResponse(json={"access_token": "entra-token", "expires_in": 3599, "token_type": "Bearer"})
        if request.path == RESOURCES_PATH:
            return ScriptedResponse(json=self.resource_pages.pop(0))
        if request.path.endswith("/providers/Microsoft.Insights/metricDefinitions"):
            return self.definitions[request.path.removesuffix("/providers/Microsoft.Insights/metricDefinitions")]
        if request.path.endswith("/providers/Microsoft.Insights/metrics"):
            resource_id = request.path.removesuffix("/providers/Microsoft.Insights/metrics")
            names = (request.param("metricnames") or "").split(",")
            return ScriptedResponse(
                json={
                    "namespace": request.param("metricnamespace"),
                    "interval": request.param("interval"),
                    "value": [self.metrics[resource_id][name] for name in names if name in self.metrics[resource_id]],
                }
            )
        raise AssertionError(f"unexpected request {request.url}")


def _api_requests(requests: list[RecordedRequest]) -> list[RecordedRequest]:
    return [request for request in requests if request.path != TOKEN_PATH]


def _next_link(skip_token: str) -> str:
    return f"https://management.azure.com{RESOURCES_PATH}?api-version=2021-04-01&%24skiptoken={skip_token}"


def test_resources_walks_next_links_filters_types_and_saves_the_next_link_first() -> None:
    azure = _Azure(
        [
            {"value": [_resource(WEB_APP, "Microsoft.Web/sites")], "nextLink": _next_link("p2")},
            {"value": [_resource(VNET, "Microsoft.Network/virtualNetworks")], "nextLink": _next_link("p3")},
            {"value": [{**_resource(DATABASE, "Microsoft.Sql/servers/databases"), "createdTime": "2026-01-02"}]},
        ]
    )

    result = _driver("microsoft.web/sites, Microsoft.Sql/servers/databases").run("resources", azure)

    assert result.raised is None
    assert [row["id"] for row in result.rows] == [WEB_APP, DATABASE]
    assert [row["resource_group"] for row in result.rows] == ["web-rg", "data-rg"]
    assert result.rows[1]["created_time"] == "2026-01-02"
    requests = _api_requests(result.requests)
    assert [request.param("$skiptoken") for request in requests] == [None, "p2", "p3"]
    assert requests[0].param("$expand") == "createdTime,changedTime,provisioningState"
    assert [state.next_link for state in result.saved_states] == [_next_link("p2"), _next_link("p3")]


def test_resources_refuses_a_next_link_off_azure_resource_manager() -> None:
    azure = _Azure([{"value": [], "nextLink": "https://attacker.example/steal"}])

    result = _driver().run("resources", azure)

    assert isinstance(result.raised, ValueError)
    assert len(_api_requests(result.requests)) == 1


def test_metric_definitions_skip_resources_without_metrics_and_resume_after_the_saved_resource() -> None:
    resources = [
        _resource(WEB_APP, "Microsoft.Web/sites"),
        _resource(VNET, "Microsoft.Network/virtualNetworks"),
        _resource(DATABASE, "Microsoft.Sql/servers/databases"),
    ]
    azure = _Azure(
        [{"value": resources}],
        definitions={
            VNET: ScriptedResponse(status=400, json={"code": "BadRequest", "message": "not supported"}),
            WEB_APP: ScriptedResponse(json={"value": [_definition("Requests", "Microsoft.Web/sites", ["Total"])]}),
        },
    )

    resume = AzureMonitorMetricsResumeConfig(resource_id=DATABASE, step=0)
    result = _driver().run("metric_definitions", azure, resume_state=resume)

    assert result.raised is None
    assert [row["resource_id"] for row in result.rows] == [WEB_APP]
    assert result.rows[0]["name"] == "Requests"
    assert result.rows[0]["dimensions"] == ["Instance"]
    definition_paths = [p for p in result.paths if p.endswith("metricDefinitions")]
    assert definition_paths == [
        f"{VNET}/providers/Microsoft.Insights/metricDefinitions",
        f"{WEB_APP}/providers/Microsoft.Insights/metricDefinitions",
    ]


def _metrics_azure() -> _Azure:
    names = [f"Metric{i:02d}" for i in range(21)]
    definitions = [_definition(name, "Microsoft.Web/sites", ["Average", "Maximum", "None"]) for name in names]
    definitions += [
        _definition("Requests", "Microsoft.Web/sites", ["Total", "Count"], primary="Total"),
        _definition("Http5xx", "Microsoft.Web/sites", ["Total"], primary="Total", isDimensionRequired=True),
        _definition("Bytes,Sent", "Microsoft.Web/sites", ["Total"], primary="Total"),
        _definition("FileCount", "Microsoft.Web/sites/files", ["Average"]),
    ]
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    return _Azure(
        [{"value": [_resource(WEB_APP, "Microsoft.Web/sites")]}],
        definitions={WEB_APP: ScriptedResponse(json={"value": definitions})},
        metrics={
            WEB_APP: {
                "Requests": _metric(
                    "Requests",
                    [
                        {"timeStamp": hour.isoformat(), "total": 12.0, "count": 3.0},
                        {"timeStamp": (hour + timedelta(hours=1)).isoformat()},
                    ],
                ),
                "Metric00": _metric("Metric00", [], error_code="InvalidSamplingType"),
                "FileCount": _metric("FileCount", [{"timeStamp": hour.isoformat(), "average": 4.5}]),
            }
        },
    )


def test_metrics_batches_by_namespace_and_aggregations_and_shapes_rows() -> None:
    last_value = datetime.now(UTC) - timedelta(hours=2)

    result = _driver().run(
        "metrics", _metrics_azure(), incremental_field="timestamp", db_incremental_field_last_value=last_value
    )

    assert result.raised is None
    metric_requests = [r for r in result.requests if r.path.endswith("/providers/Microsoft.Insights/metrics")]
    assert [(r.param("metricnamespace"), r.param("aggregation")) for r in metric_requests] == [
        ("Microsoft.Web/sites", "Average,Maximum"),
        ("Microsoft.Web/sites", "Average,Maximum"),
        ("Microsoft.Web/sites", "Total,Count"),
        ("Microsoft.Web/sites/files", "Average"),
    ]
    assert [len((r.param("metricnames") or "").split(",")) for r in metric_requests] == [20, 1, 1, 1]
    assert metric_requests[2].param("metricnames") == "Requests"
    assert {r.param("interval") for r in metric_requests} == {"PT1H"}
    expected_start = last_value.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert {(r.param("timespan") or "").split("/")[0] for r in metric_requests} == {expected_start}

    assert [(row["namespace"], row["name"]) for row in result.rows] == [
        ("Microsoft.Web/sites", "Requests"),
        ("Microsoft.Web/sites/files", "FileCount"),
    ]
    requests_row = result.rows[0]
    assert requests_row["resource_id"] == WEB_APP
    assert requests_row["resource_type"] == "Microsoft.Web/sites"
    assert requests_row["total"] == 12.0 and requests_row["count"] == 3.0 and requests_row["average"] is None
    assert isinstance(requests_row["timestamp"], datetime)
    assert result.response is not None and result.response.sort_mode is None


@pytest.mark.parametrize(
    "should_use_incremental_field, expected_days_back",
    [(True, 0), (False, 30)],
)
def test_metrics_full_refresh_reads_the_history_window_in_week_long_requests(
    should_use_incremental_field: bool, expected_days_back: int
) -> None:
    azure = _Azure(
        [{"value": [_resource(WEB_APP, "Microsoft.Web/sites")]}],
        definitions={
            WEB_APP: ScriptedResponse(json={"value": [_definition("Requests", "Microsoft.Web/sites", ["Total"])]})
        },
        metrics={WEB_APP: {}},
    )
    last_value = datetime.now(UTC) - timedelta(hours=3)

    result = _driver().run(
        "metrics",
        azure,
        incremental_field="timestamp",
        db_incremental_field_last_value=last_value,
        should_use_incremental_field=should_use_incremental_field,
    )

    assert result.raised is None
    spans = [r.param("timespan") or "" for r in result.requests if r.path.endswith("/Microsoft.Insights/metrics")]
    first_start = datetime.fromisoformat(spans[0].split("/")[0].replace("Z", "+00:00"))
    assert (datetime.now(UTC) - first_start).days == expected_days_back
    expected_requests = 1 if should_use_incremental_field else 5
    assert len(spans) == expected_requests
    assert all(spans[i].split("/")[1] == spans[i + 1].split("/")[0] for i in range(len(spans) - 1))


def test_metrics_resume_keeps_the_saved_window_and_skips_finished_batches() -> None:
    window_end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    window_start = window_end - timedelta(days=10)
    resume = AzureMonitorMetricsResumeConfig(
        resource_id=WEB_APP,
        step=1,
        window_start=window_start.isoformat(),
        window_end=window_end.isoformat(),
    )

    result = _driver().run(
        "metrics",
        _metrics_azure(),
        incremental_field="timestamp",
        db_incremental_field_last_value=datetime.now(UTC) - timedelta(hours=1),
        resume_state=resume,
    )

    assert result.raised is None
    metric_requests = [r for r in result.requests if r.path.endswith("/providers/Microsoft.Insights/metrics")]
    # Two week-long windows times four batches, minus the two batches the earlier attempt finished.
    assert len(metric_requests) == 6
    assert metric_requests[0].param("metricnames") == "Requests"
    assert (metric_requests[0].param("timespan") or "").startswith(window_start.strftime("%Y-%m-%dT%H"))
    assert [state.step for state in result.saved_states] == [2, 3, 4, 5, 6, 7]
    assert {state.window_start for state in result.saved_states} == {window_start.isoformat()}


def test_metrics_permission_denied_fails_with_the_non_retryable_message() -> None:
    azure = _Azure(
        [{"value": [_resource(WEB_APP, "Microsoft.Web/sites")]}],
        definitions={
            WEB_APP: ScriptedResponse(
                status=403,
                json={
                    "error": {
                        "code": "AuthorizationFailed",
                        "message": "The client does not have authorization to perform action "
                        "'microsoft.insights/metricDefinitions/read'.",
                    }
                },
            )
        },
    )

    result = _driver().run("metric_definitions", azure)

    assert result.raised is not None
    assert "403 Client Error: Forbidden for url: https://management.azure.com" in str(result.raised)


def _probe(status: int, body: dict[str, Any]) -> Any:
    def respond(request: RecordedRequest) -> ScriptedResponse:
        if request.path == TOKEN_PATH:
            return ScriptedResponse(json={"access_token": "entra-token", "expires_in": 3599})
        return ScriptedResponse(status=status, json=body)

    return respond


@pytest.mark.parametrize(
    "script, subscription_id, expected",
    [
        (_probe(200, {"value": []}), SUBSCRIPTION, (True, None)),
        (
            _probe(403, {"error": {"code": "AuthorizationFailed", "message": "no access"}}),
            SUBSCRIPTION,
            (False, "Monitoring Reader"),
        ),
        (
            _probe(404, {"error": {"code": "SubscriptionNotFound", "message": "not found"}}),
            SUBSCRIPTION,
            (False, "could not find this subscription"),
        ),
        (
            lambda _request: ScriptedResponse(
                status=401,
                json={
                    "error": "invalid_client",
                    "error_description": "AADSTS7000215: Invalid client secret provided.",
                },
            ),
            SUBSCRIPTION,
            (False, "AADSTS7000215"),
        ),
        (_probe(200, {}), "not-a-guid", (False, "must be a GUID")),
    ],
)
def test_validate_credentials(script: Any, subscription_id: str, expected: tuple[bool, str | None]) -> None:
    with scripted_network(script):
        ok, message = validate_credentials(TENANT, "client-id", "client-secret", subscription_id)

    assert ok is expected[0]
    if expected[1] is None:
        assert message is None
    else:
        assert message is not None and expected[1] in message
