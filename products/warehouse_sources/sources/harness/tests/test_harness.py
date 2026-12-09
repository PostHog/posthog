import json
from collections.abc import Iterable, Iterator
from http import HTTPStatus
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from unittest.mock import MagicMock, patch

from requests import Response
from requests.exceptions import HTTPError

from products.warehouse_sources.sources.harness._config import HarnessSourceConfig
from products.warehouse_sources.sources.harness.harness import HarnessResumeConfig, harness_source
from products.warehouse_sources.sources.harness.source import HarnessSource
from products.warehouse_sources.sources.sdk import ResumableSourceManager, SourceResponse
from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    always,
    scripted_network,
)

SESSION_FACTORY = "products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.rest_client.make_tracked_session"


def items(response: SourceResponse) -> Iterable[Any]:
    return cast(Iterable[Any], response.items())


@pytest.fixture
def config() -> HarnessSourceConfig:
    return HarnessSourceConfig(
        api_key="fake-token", account_id="example-account", organization_id="example-org", project_id="example-project"
    )


@pytest.fixture
def driver(config: HarnessSourceConfig) -> SourceDriver:
    return SourceDriver(HarnessSource(), config)


@pytest.fixture
def manager() -> MagicMock:
    result = MagicMock(spec=ResumableSourceManager)
    result.can_resume.return_value = False
    return result


@pytest.fixture
def transport() -> Iterator[MagicMock]:
    with patch(SESSION_FACTORY) as factory:
        session = factory.return_value
        session.headers = {}
        session.prepare_request.side_effect = lambda request: request.prepare()
        yield session


def response(body: dict[str, Any], status: int = 200) -> Response:
    result = Response()
    result.status_code = status
    result.reason = HTTPStatus(status).phrase
    result.url = "https://app.harness.io/pipeline/api/pipelines/list"
    result._content = json.dumps(body).encode()
    result.headers["Content-Type"] = "application/json"
    return result


@pytest.mark.parametrize(
    ("name", "path", "method", "body", "row", "expected"),
    [
        (
            "pipelines",
            "/pipeline/api/pipelines/list",
            "POST",
            {"filterType": "PipelineSetup"},
            {"identifier": "build", "createdAt": 100},
            {"identifier": "build", "createdAt": 100},
        ),
        (
            "executions",
            "/pipeline/api/pipelines/execution/summary",
            "POST",
            {"filterType": "PipelineExecution"},
            {"planExecutionId": "run-1", "status": "Running"},
            {"planExecutionId": "run-1", "status": "Running"},
        ),
        (
            "services",
            "/ng/api/servicesV2",
            "GET",
            None,
            {"service": {"identifier": "web"}, "createdAt": 100, "lastModifiedAt": 200},
            {"identifier": "web", "createdAt": 100, "lastModifiedAt": 200},
        ),
        (
            "environments",
            "/ng/api/environmentsV2",
            "GET",
            None,
            {"environment": {"identifier": "production", "type": "Production"}, "createdAt": 100},
            {"identifier": "production", "type": "Production", "createdAt": 100},
        ),
    ],
)
def test_requests_and_pagination(
    config: HarnessSourceConfig,
    manager: MagicMock,
    transport: MagicMock,
    name: str,
    path: str,
    method: str,
    body: dict[str, str] | None,
    row: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    transport.send.side_effect = [
        response({"data": {"content": [row], "totalPages": 2}}),
        response({"data": {"content": [row], "totalPages": 2}}),
    ]
    source = harness_source(config, name, 1, "job", manager)
    assert list(items(source)) == [[expected], [expected]]
    assert transport.send.call_count == 2
    for page, call in enumerate(transport.send.call_args_list):
        request = call.args[0]
        assert urlsplit(request.url).path == path
        assert request.method == method
        assert request.headers["x-api-key"] == "fake-token"
        assert parse_qs(urlsplit(request.url).query) == {
            "accountIdentifier": ["example-account"],
            "orgIdentifier": ["example-org"],
            "projectIdentifier": ["example-project"],
            "size": ["100"],
            "page": [str(page)],
        }
        assert (json.loads(request.body) if request.body else None) == body
        assert call.kwargs["allow_redirects"] is False
    manager.save_state.assert_called_once_with(HarnessResumeConfig(page=1))
    manager.clear_state.assert_not_called()
    assert source.on_complete is not None
    source.on_complete()
    manager.clear_state.assert_called_once()


@pytest.mark.parametrize(
    ("status", "schema", "valid", "message", "path", "page_param", "size_param"),
    [
        (200, None, True, None, "/pipeline/api/pipelines/list", "page", "size"),
        (403, None, True, None, "/pipeline/api/pipelines/list", "page", "size"),
        (403, "services", False, "view permission", "/ng/api/servicesV2", "page", "size"),
        (403, "infrastructures", False, "view permission", "/ng/api/environmentsV2", "page", "size"),
        (200, "organizations", True, None, "/ng/api/organizations", "pageIndex", "pageSize"),
        (
            400,
            None,
            False,
            "account, organization, project, and region",
            "/pipeline/api/pipelines/list",
            "page",
            "size",
        ),
        (
            404,
            None,
            False,
            "account, organization, project, and region",
            "/pipeline/api/pipelines/list",
            "page",
            "size",
        ),
    ],
)
def test_credential_probe(
    config: HarnessSourceConfig,
    status: int,
    schema: str | None,
    valid: bool,
    message: str | None,
    path: str,
    page_param: str,
    size_param: str,
) -> None:
    with scripted_network(
        [ScriptedResponse(status=status, json={"data": {"content": [], "totalPages": 0}})]
    ) as network:
        result, error = HarnessSource().validate_credentials(config, 1, schema)
    assert result is valid
    if message is None:
        assert error is None
    else:
        assert error is not None and message in error
    assert len(network.requests_log) == 1
    request = network.requests_log[0]
    assert request.headers["x-api-key"] == "fake-token"
    assert request.param(size_param) == "1"
    assert request.param(page_param) == "0"
    assert request.path == path


@pytest.mark.parametrize("status", [401, 403])
def test_sync_auth_errors_are_terminal(driver: SourceDriver, status: int) -> None:
    result = driver.run("executions", [ScriptedResponse(status=status, json={})])
    assert isinstance(result.raised, HTTPError)
    assert any(pattern in str(result.raised) for pattern in HarnessSource().get_non_retryable_errors())
    assert len(result.requests) == 1


@pytest.mark.parametrize("status", [429, 500, 503])
def test_transient_probe_errors_report_an_unreachable_vendor(config: HarnessSourceConfig, status: int) -> None:
    with scripted_network(always(ScriptedResponse(status=status, json={}))) as network:
        assert HarnessSource().validate_credentials(config, 1) == (
            False,
            "Couldn't reach Harness to check your credentials. Try again in a few minutes.",
        )
    assert len(network.requests_log) == 5


@pytest.mark.parametrize("region", ["invalid", "https://example.com", "http://127.0.0.1", ""])
def test_invalid_region_never_sends_token(config: HarnessSourceConfig, region: str) -> None:
    config.region = cast(Any, region)
    with scripted_network([]) as network:
        assert HarnessSource().validate_credentials(config, 1) == (False, "Select a supported Harness region.")
    result = SourceDriver(HarnessSource(), config).run("services", [])
    assert isinstance(result.raised, ValueError)
    assert "supported Harness region" in str(result.raised)
    assert network.requests_log == []
    assert result.requests == []


@pytest.mark.parametrize(
    ("name", "body", "error"),
    [
        ("pipelines", {"status": "ERROR"}, "Required data_selector"),
        ("pipelines", {"data": {"content": [{}]}}, "without an identifier"),
        ("services", {"data": {"content": [{"service": None}]}}, "without an identifier"),
        ("environments", {"data": {"content": [{"environment": {}}]}}, "without an identifier"),
        ("projects", {"data": {"content": [{"project": {"identifier": "web"}}]}}, "without an identifier"),
        ("license_usage", {"status": "ERROR"}, "Required data_selector"),
        ("license_usage", {"data": [{"module": "CD"}, {"module": "CD"}]}, "returned 2 license usage objects"),
    ],
)
def test_malformed_response_fails(driver: SourceDriver, name: str, body: dict[str, Any], error: str) -> None:
    result = driver.run(name, [ScriptedResponse(json=body)])
    assert isinstance(result.raised, ValueError)
    assert error in str(result.raised)
    assert result.saved_states == []


@pytest.mark.parametrize(
    ("name", "path", "row", "expected"),
    [
        (
            "organizations",
            "/ng/api/organizations",
            {"organization": {"identifier": "default", "name": "Default"}, "harnessManaged": True},
            {"identifier": "default", "name": "Default", "harnessManaged": True},
        ),
        (
            "projects",
            "/ng/api/projects",
            {"project": {"orgIdentifier": "default", "identifier": "web"}, "isFavorite": False},
            {"orgIdentifier": "default", "identifier": "web", "isFavorite": False},
        ),
    ],
)
def test_account_tables_page_across_the_account(
    driver: SourceDriver, name: str, path: str, row: dict[str, Any], expected: dict[str, Any]
) -> None:
    page = {"data": {"content": [row], "totalPages": 2}}
    result = driver.run(name, [ScriptedResponse(json=page), ScriptedResponse(json=page)])
    assert result.raised is None
    assert result.rows == [expected, expected]
    assert result.paths == [path, path]
    assert result.params("pageIndex") == ["0", "1"]
    assert result.params("pageSize") == ["100", "100"]
    assert result.params("accountIdentifier") == ["example-account", "example-account"]
    assert result.params("orgIdentifier") == [None, None]
    assert result.params("projectIdentifier") == [None, None]


def license_usage_responder(instances_data: Any) -> Any:
    def respond(request: RecordedRequest) -> ScriptedResponse:
        if request.param("CDLicenseType") == "SERVICE_INSTANCES":
            return ScriptedResponse(json={"status": "SUCCESS", "data": instances_data})
        return ScriptedResponse(
            json={
                "status": "SUCCESS",
                "data": {
                    "accountIdentifier": "example-account",
                    "timestamp": int(request.param("timestamp") or 0),
                    "className": "CDLicenseUsageDTO",
                    "activeServices": {"count": 3, "displayName": "Last 30 Days"},
                },
            }
        )

    return respond


def test_license_usage_requests_each_license_type(driver: SourceDriver) -> None:
    result = driver.run("license_usage", license_usage_responder({"module": "CD", "activeServiceInstances": 12}))
    assert result.raised is None
    assert [(row["module"], row["cdLicenseType"]) for row in result.rows] == [
        ("CD", "SERVICES"),
        ("CD", "SERVICE_INSTANCES"),
    ]
    assert result.rows[0]["activeServices"]["count"] == 3
    assert result.rows[1]["activeServiceInstances"] == 12
    assert result.paths == ["/ng/api/usage/CD", "/ng/api/usage/CD"]
    assert result.params("CDLicenseType") == ["SERVICES", "SERVICE_INSTANCES"]
    assert result.params("accountIdentifier") == ["example-account", "example-account"]
    assert result.params("projectIdentifier") == [None, None]
    [timestamp] = set(result.params("timestamp"))
    assert int(timestamp or 0) > 0


@pytest.mark.parametrize("instances_data", [None, []])
def test_license_usage_fails_when_a_license_type_is_missing(driver: SourceDriver, instances_data: Any) -> None:
    result = driver.run("license_usage", license_usage_responder(instances_data))
    assert isinstance(result.raised, ValueError)
    assert "0 license usage objects for SERVICE_INSTANCES" in str(result.raised)


@pytest.mark.parametrize(
    ("status", "data", "message"),
    [
        (200, {"module": "CD", "className": "CDLicenseUsageDTO"}, None),
        (200, None, "no Continuous Delivery license usage"),
        (403, {}, "in your account for the organizations, projects, and license usage tables"),
    ],
)
def test_license_usage_probe_reads_one_license_type(
    config: HarnessSourceConfig, status: int, data: Any, message: str | None
) -> None:
    with scripted_network([ScriptedResponse(status=status, json={"data": data})]) as network:
        result, error = HarnessSource().validate_credentials(config, 1, "license_usage")
    assert result is (message is None)
    assert error is None if message is None else message in (error or "")
    [request] = network.requests_log
    assert request.path == "/ng/api/usage/CD"
    assert request.param("CDLicenseType") == "SERVICES"
    assert int(request.param("timestamp") or 0) > 0
    assert request.param("page") is None


def infrastructure_responder(request: RecordedRequest) -> ScriptedResponse:
    if request.path == "/ng/api/environmentsV2":
        return ScriptedResponse(
            json={
                "data": {
                    "content": [{"environment": {"identifier": "staging"}}, {"environment": {"identifier": "prod"}}],
                    "totalPages": 1,
                }
            }
        )
    page = request.param("page")
    total_pages = 2 if request.param("environmentIdentifier") == "staging" else 1
    row = {"infrastructure": {"identifier": "k8s", "type": "KubernetesDirect"}, "createdAt": 100}
    return ScriptedResponse(
        json={"data": {"content": [row] if page != "1" else [{**row, "createdAt": 200}], "totalPages": total_pages}}
    )


def test_infrastructures_fan_out_over_environments(driver: SourceDriver) -> None:
    result = driver.run("infrastructures", infrastructure_responder)
    assert result.raised is None
    assert result.rows == [
        {"identifier": "k8s", "type": "KubernetesDirect", "createdAt": 100, "environmentRef": "staging"},
        {"identifier": "k8s", "type": "KubernetesDirect", "createdAt": 200, "environmentRef": "staging"},
        {"identifier": "k8s", "type": "KubernetesDirect", "createdAt": 100, "environmentRef": "prod"},
    ]
    infrastructure_requests = [r for r in result.requests if r.path == "/ng/api/infrastructures"]
    assert [(r.param("environmentIdentifier"), r.param("page")) for r in infrastructure_requests] == [
        ("staging", "0"),
        ("staging", "1"),
        ("prod", "0"),
    ]
    assert {r.param("projectIdentifier") for r in result.requests} == {"example-project"}
    assert result.committed_states[-1].completed == [
        "/ng/api/infrastructures?environmentIdentifier=prod",
        "/ng/api/infrastructures?environmentIdentifier=staging",
    ]


def test_infrastructures_resume_skips_completed_environments(driver: SourceDriver) -> None:
    result = driver.run(
        "infrastructures",
        infrastructure_responder,
        resume_state=HarnessResumeConfig(completed=["/ng/api/infrastructures?environmentIdentifier=staging"]),
    )
    assert result.raised is None
    assert [row["environmentRef"] for row in result.rows] == ["prod"]
    assert [r.param("environmentIdentifier") for r in result.requests if r.path == "/ng/api/infrastructures"] == [
        "prod"
    ]


def test_user_groups_page_the_selected_project(driver: SourceDriver) -> None:
    page = {"data": {"content": [{"identifier": "release-managers", "name": "Release managers"}], "totalPages": 2}}
    result = driver.run("user_groups", [ScriptedResponse(json=page), ScriptedResponse(json=page)])
    assert result.raised is None
    assert [row["identifier"] for row in result.rows] == ["release-managers", "release-managers"]
    assert result.paths == ["/ng/api/user-groups", "/ng/api/user-groups"]
    assert result.params("pageIndex") == ["0", "1"]
    assert result.params("pageSize") == ["100", "100"]
    assert result.params("projectIdentifier") == ["example-project", "example-project"]


EXECUTIONS = [
    {"planExecutionId": "run-1", "pipelineIdentifier": "build"},
    {"planExecutionId": "run-2", "pipelineIdentifier": "deploy"},
    {"planExecutionId": "run-3", "pipelineIdentifier": "deploy"},
]

CHILD_BODIES: dict[str, dict[str, Any]] = {
    "approval_instances": {
        "run-1": [
            {"id": "approval-1", "type": "HarnessApproval", "status": "APPROVED", "created": 100},
            {"id": "approval-2", "type": "JiraApproval", "status": "REJECTED", "created": 200},
        ],
        "run-2": [],
    },
    "execution_notes": {
        "run-1": {"status": "SUCCESS", "data": {"notes": "Rolled back after the canary failed."}},
        "run-2": {"status": "SUCCESS", "data": {"notes": ""}},
    },
    "execution_annotations": {
        "run-1": {
            "status": "SUCCESS",
            "data": {
                "planExecutionId": "run-1",
                "annotations": [
                    {"contextId": "ctx-a", "summary": "Canary started", "priority": 1},
                    {"contextId": "ctx-b", "summary": "Canary failed", "priority": 2},
                ],
            },
        },
        "run-2": {"status": "SUCCESS", "data": None},
    },
}


def execution_child_responder(name: str) -> Any:
    def respond(request: RecordedRequest) -> ScriptedResponse:
        if request.path == "/pipeline/api/pipelines/execution/summary":
            return ScriptedResponse(json={"data": {"content": EXECUTIONS, "totalPages": 1}})
        execution = next(e["planExecutionId"] for e in EXECUTIONS if e["planExecutionId"] in request.path.split("/"))
        body = CHILD_BODIES[name].get(execution)
        return ScriptedResponse(status=404, json={"status": "ERROR"}) if body is None else ScriptedResponse(json=body)

    return respond


@pytest.mark.parametrize(
    ("name", "paths", "query", "account_header", "expected"),
    [
        (
            "approval_instances",
            [f"/v1/orgs/example-org/projects/example-project/approvals/execution/run-{n}" for n in (1, 2, 3)],
            {},
            "example-account",
            [
                {
                    "id": "approval-1",
                    "type": "HarnessApproval",
                    "status": "APPROVED",
                    "created": 100,
                    "planExecutionId": "run-1",
                },
                {
                    "id": "approval-2",
                    "type": "JiraApproval",
                    "status": "REJECTED",
                    "created": 200,
                    "planExecutionId": "run-1",
                },
            ],
        ),
        (
            "execution_notes",
            [f"/pipeline/api/pipelines/execution/run-{n}/notes" for n in (1, 2, 3)],
            {"accountIdentifier": ("example-account",)},
            None,
            [{"notes": "Rolled back after the canary failed.", "planExecutionId": "run-1"}],
        ),
        (
            "execution_annotations",
            [f"/pipeline/api/pipelines/execution/run-{n}/annotations" for n in (1, 2, 3)],
            {
                "accountIdentifier": ("example-account",),
                "orgIdentifier": ("example-org",),
                "projectIdentifier": ("example-project",),
                "pipelineIdentifier": ("build",),
            },
            None,
            [
                {"contextId": "ctx-a", "summary": "Canary started", "priority": 1, "planExecutionId": "run-1"},
                {"contextId": "ctx-b", "summary": "Canary failed", "priority": 2, "planExecutionId": "run-1"},
            ],
        ),
    ],
)
def test_execution_children_fan_out_over_executions(
    driver: SourceDriver,
    name: str,
    paths: list[str],
    query: dict[str, tuple[str, ...]],
    account_header: str | None,
    expected: list[dict[str, Any]],
) -> None:
    result = driver.run(name, execution_child_responder(name))
    assert result.raised is None
    assert result.rows == expected
    children = [r for r in result.requests if r.path != "/pipeline/api/pipelines/execution/summary"]
    assert [r.path for r in children] == paths
    assert all(r.method == "GET" for r in children)
    assert dict(children[0].query) == query
    assert {r.headers.get("harness-account") for r in children} == {account_header}
    assert children[1].param("pipelineIdentifier") == ("deploy" if "pipelineIdentifier" in query else None)


def test_execution_child_resume_skips_completed_executions(driver: SourceDriver) -> None:
    result = driver.run(
        "execution_notes",
        execution_child_responder("execution_notes"),
        resume_state=HarnessResumeConfig(completed=["/pipeline/api/pipelines/execution/run-1/notes"]),
    )
    assert result.raised is None
    assert result.rows == []
    assert [r.path for r in result.requests if r.path.endswith("/notes")] == [
        "/pipeline/api/pipelines/execution/run-2/notes",
        "/pipeline/api/pipelines/execution/run-3/notes",
    ]


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("approval_instances", [{"type": "HarnessApproval"}]),
        ("execution_annotations", {"data": {"annotations": [{"summary": "No context"}]}}),
    ],
)
def test_execution_child_row_without_identifier_fails(driver: SourceDriver, name: str, body: Any) -> None:
    def respond(request: RecordedRequest) -> ScriptedResponse:
        if request.path == "/pipeline/api/pipelines/execution/summary":
            return ScriptedResponse(json={"data": {"content": EXECUTIONS[:1], "totalPages": 1}})
        return ScriptedResponse(json=body)

    result = driver.run(name, respond)
    assert isinstance(result.raised, ValueError)
    assert "without an identifier" in str(result.raised)


def paged_executions_responder(request: RecordedRequest) -> ScriptedResponse:
    if request.path == "/pipeline/api/pipelines/execution/summary":
        page = int(request.param("page") or 0)
        rows = [{"planExecutionId": f"run-{page}-{n}", "pipelineIdentifier": "build"} for n in range(2)]
        return ScriptedResponse(json={"data": {"content": rows, "totalPages": 4}})
    return ScriptedResponse(json={"data": {"notes": f"Notes for {request.path.split('/')[-2]}."}})


def test_execution_child_state_keeps_only_recent_parent_pages(driver: SourceDriver) -> None:
    result = driver.run("execution_notes", paged_executions_responder)
    assert result.raised is None
    assert len(result.rows) == 8
    assert max(len(state.completed or []) for state in result.saved_states) <= 4
    assert result.saved_states[-1].parent == {"page": 2}
    assert result.saved_states[-1].completed == [
        f"/pipeline/api/pipelines/execution/run-{page}-{n}/notes" for page in (2, 3) for n in range(2)
    ]


def test_execution_child_resume_starts_at_the_saved_parent_page(driver: SourceDriver) -> None:
    result = driver.run(
        "execution_notes",
        paged_executions_responder,
        resume_state=HarnessResumeConfig(
            completed=["/pipeline/api/pipelines/execution/run-2-0/notes"], parent={"page": 2}
        ),
    )
    assert result.raised is None
    parent_pages = [r.param("page") for r in result.requests if r.path.endswith("/summary")]
    assert parent_pages == ["2", "3"]
    assert [row["planExecutionId"] for row in result.rows] == ["run-2-1", "run-3-0", "run-3-1"]
