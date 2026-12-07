from collections.abc import Iterable
from typing import Any, cast

import pytest
from unittest.mock import MagicMock, patch

import requests_mock
from requests.exceptions import HTTPError

from products.warehouse_sources.sources.clarifai._config import ClarifaiSourceConfig
from products.warehouse_sources.sources.clarifai.clarifai import ClarifaiClient, ClarifaiResumeConfig
from products.warehouse_sources.sources.clarifai.source import ClarifaiSource
from products.warehouse_sources.sources.sdk import RESTClientRetryableError, ResumableSourceManager
from products.warehouse_sources.sources.sdk.testing import (
    ScriptedResponse,
    SourceDriver,
    always,
    route,
    scripted_network,
)

USER_PATH = "/v2/users/example-user/"
APP_PATH = USER_PATH + "apps/example-app/"
USER_URL = "https://api.clarifai.com" + USER_PATH
BASE_URL = "https://api.clarifai.com" + APP_PATH
ROOT_URL = "https://api.clarifai.com/v2/"


@pytest.fixture
def config() -> ClarifaiSourceConfig:
    return ClarifaiSourceConfig(personal_access_token="fake-clarifai-pat", user_id="example-user", app_id="example-app")


@pytest.fixture
def manager() -> MagicMock:
    manager = MagicMock(spec=ResumableSourceManager)
    manager.can_resume.return_value = False
    return manager


class TestClarifaiTransport:
    @staticmethod
    def _driver(config: ClarifaiSourceConfig) -> SourceDriver:
        return SourceDriver(ClarifaiSource(), config)

    @pytest.mark.parametrize(
        ("endpoint", "url", "data_key", "extra_params"),
        [
            ("models", BASE_URL + "models", "models", {}),
            ("workflows", BASE_URL + "workflows", "workflows", {}),
            ("datasets", BASE_URL + "datasets", "datasets", {}),
            ("concepts", BASE_URL + "concepts", "concepts", {}),
            ("inputs", BASE_URL + "inputs", "inputs", {}),
            ("concept_relations", BASE_URL + "concepts/relations", "concept_relations", {}),
            ("annotations", BASE_URL + "annotations", "annotations", {"list_all_annotations": ["true"]}),
            ("evaluations", BASE_URL + "evaluations", "eval_metrics", {"show_failed_metrics": ["true"]}),
            ("tasks", BASE_URL + "tasks", "tasks", {"including_label_order_tasks": ["true"]}),
            ("collaborators", BASE_URL + "collaborators", "collaborators", {"list_all_collaborators": ["true"]}),
            ("pipelines", BASE_URL + "pipelines", "pipelines", {}),
            ("apps", USER_URL + "apps", "apps", {}),
            ("searches", BASE_URL + "searches", "searches", {}),
            ("label_orders", BASE_URL + "label_orders", "label_orders", {}),
            ("compute_clusters", USER_URL + "compute_clusters", "compute_clusters", {}),
            ("deployments", USER_URL + "deployments", "deployments", {}),
        ],
    )
    @pytest.mark.parametrize("resume_page", [None, 4])
    def test_pagination_and_resume(
        self,
        config: ClarifaiSourceConfig,
        manager: MagicMock,
        endpoint: str,
        url: str,
        data_key: str,
        extra_params: dict[str, list[str]],
        resume_page: int | None,
    ) -> None:
        if resume_page is not None:
            manager.can_resume.return_value = True
            manager.load_state.return_value = ClarifaiResumeConfig(page=resume_page)
        first_page = resume_page or 1
        with requests_mock.Mocker() as http:
            http.get(
                url,
                [
                    {"json": {"status": {"code": 10000}, data_key: [{"id": "row-1"}]}},
                    {"json": {"status": {"code": 10000}, data_key: [{"id": "row-2"}]}},
                    {"json": {"status": {"code": 10000}, data_key: []}},
                ],
            )
            response = ClarifaiClient(config, 42, "v2").source(endpoint, "test-job", manager)
            rows = [row for page in cast(Iterable[list[dict[str, Any]]], response.items()) for row in page]
            assert rows == [{"id": "row-1"}, {"id": "row-2"}]
            assert [request.qs for request in http.request_history] == [
                {"page": [str(page)], "per_page": ["128"], **extra_params} for page in range(first_page, first_page + 3)
            ]
            assert all(request.headers["Authorization"] == "Key fake-clarifai-pat" for request in http.request_history)
            assert all(request.timeout == (10, 60) for request in http.request_history)
            assert [call.args[0] for call in manager.save_state.call_args_list] == [
                ClarifaiResumeConfig(page=first_page + 1),
                ClarifaiResumeConfig(page=first_page + 2),
            ]
            assert response.on_complete is not None
            response.on_complete()
            manager.clear_state.assert_called_once_with()

    @pytest.mark.parametrize("probe", [False, True])
    def test_status_codes_read_one_unpaginated_page_at_the_root(
        self, config: ClarifaiSourceConfig, manager: MagicMock, probe: bool
    ) -> None:
        statuses = [
            {"code": 10000, "description": "Ok"},
            {"code": 11007, "description": "Insufficient scopes", "details": "", "http_status_code": 403},
        ]
        with requests_mock.Mocker() as http:
            # A second request, which only a paginated read sends, fails at once.
            http.get(
                ROOT_URL + "status_codes",
                [{"json": {"status": {"code": 10000}, "statuses": statuses}}, {"json": {"status": {"code": 11101}}}],
            )
            if probe:
                assert ClarifaiSource().validate_credentials(config, 42, "status_codes") == (True, None)
            else:
                response = ClarifaiClient(config, 42, "v2").source("status_codes", "test-job", manager)
                rows = [row for page in cast(Iterable[list[dict[str, Any]]], response.items()) for row in page]
                assert rows == statuses
                assert response.primary_keys == ["code"]
                manager.save_state.assert_not_called()
            assert len(http.request_history) == 1
            assert http.request_history[0].qs == {}
            assert http.request_history[0].headers["Authorization"] == "Key fake-clarifai-pat"

    @pytest.mark.parametrize(
        ("endpoint", "prefix", "parent", "parent_key", "child_suffix", "data_key", "child_row", "expected_row"),
        [
            (
                "dataset_inputs",
                APP_PATH,
                "datasets",
                "dataset_id",
                "inputs",
                "dataset_inputs",
                {"input": {"id": "input-1"}},
                {"input": {"id": "input-1"}, "input_id": "input-1"},
            ),
            (
                "model_versions",
                APP_PATH,
                "models",
                "model_id",
                "versions",
                "model_versions",
                {"id": "version-1"},
                {"id": "version-1"},
            ),
            (
                "pipeline_versions",
                APP_PATH,
                "pipelines",
                "pipeline_id",
                "versions",
                "pipeline_versions",
                {"id": "version-1"},
                {"id": "version-1"},
            ),
            (
                "nodepools",
                USER_PATH,
                "compute_clusters",
                "compute_cluster_id",
                "nodepools",
                "nodepools",
                {"id": "pool-1", "compute_cluster": {"id": "parent", "key": {"id": "fake-cluster-key"}}},
                {"id": "pool-1", "compute_cluster": {"id": "parent"}},
            ),
        ],
    )
    @pytest.mark.parametrize("resumed", [False, True])
    def test_fan_out_pagination_and_resume(
        self,
        config: ClarifaiSourceConfig,
        endpoint: str,
        prefix: str,
        parent: str,
        parent_key: str,
        child_suffix: str,
        data_key: str,
        child_row: dict[str, Any],
        expected_row: dict[str, Any],
        resumed: bool,
    ) -> None:
        def ok(key: str, rows: list[dict[str, Any]]) -> ScriptedResponse:
            return ScriptedResponse(json={"status": {"code": 10000}, key: rows})

        script = route(
            {
                f"{prefix}{parent}": [
                    ok(
                        parent,
                        [
                            {"id": "parent-1"},
                            {"id": "main-row", "user_id": "clarifai", "app_id": "main"},
                            {"id": "parent-2", "user_id": "example-user", "app_id": "example-app"},
                        ],
                    ),
                    ok(parent, []),
                ],
                f"{prefix}{parent}/parent-1/{child_suffix}": [ok(data_key, [child_row]), ok(data_key, [])],
                f"{prefix}{parent}/parent-2/{child_suffix}": [
                    ok(data_key, [child_row]),
                    ok(data_key, [child_row]),
                    ok(data_key, []),
                ],
            }
        )
        resume_state = (
            ClarifaiResumeConfig(
                fanout_state={"completed": [f"{parent}/parent-1/{child_suffix}"], "current": None, "child_state": None}
            )
            if resumed
            else None
        )
        result = self._driver(config).run(endpoint, script, resume_state=resume_state)

        assert result.raised is None
        expected_parents = ["parent-2"] * 2 if resumed else ["parent-1", "parent-2", "parent-2"]
        assert result.rows == [{**expected_row, parent_key: parent_id} for parent_id in expected_parents]
        child_requests = [request for request in result.requests if request.path.endswith(child_suffix)]
        assert [(request.path.split("/")[-2], request.param("page")) for request in child_requests] == (
            [] if resumed else [("parent-1", "1"), ("parent-1", "2")]
        ) + [("parent-2", "1"), ("parent-2", "2"), ("parent-2", "3")]
        assert all(request.param("per_page") == "128" for request in result.requests)
        assert result.final_state is None or result.final_state.page is None

    def test_pipeline_version_runs_walk_pipelines_and_versions(self, config: ClarifaiSourceConfig) -> None:
        prefix = "/v2/users/example-user/apps/example-app/pipelines"

        def ok(key: str, rows: list[dict[str, Any]]) -> ScriptedResponse:
            return ScriptedResponse(json={"status": {"code": 10000}, key: rows})

        script = route(
            {
                prefix: [
                    ok(
                        "pipelines",
                        [{"id": "pipe-1"}, {"id": "main-pipe", "user_id": "clarifai", "app_id": "main"}],
                    ),
                    ok("pipelines", []),
                ],
                # A version row without pipeline_id still binds the run path through its parent.
                f"{prefix}/pipe-1/versions": [
                    ok("pipeline_versions", [{"id": "v1"}, {"id": "v2", "pipeline_id": "pipe-1"}]),
                    ok("pipeline_versions", []),
                ],
                f"{prefix}/pipe-1/versions/v1/runs": [
                    ok("pipeline_version_runs", [{"id": "run-1"}]),
                    ok("pipeline_version_runs", [{"id": "run-2"}]),
                    ok("pipeline_version_runs", []),
                ],
                f"{prefix}/pipe-1/versions/v2/runs": [ok("pipeline_version_runs", [])],
            }
        )
        result = self._driver(config).run("pipeline_version_runs", script)

        assert result.raised is None
        assert result.rows == [
            {"id": "run-1", "pipeline_id": "pipe-1", "pipeline_version_id": "v1"},
            {"id": "run-2", "pipeline_id": "pipe-1", "pipeline_version_id": "v1"},
        ]
        assert not any("main-pipe" in request.path for request in result.requests)
        assert all(request.param("per_page") == "128" for request in result.requests)

    @pytest.mark.parametrize(
        ("endpoint", "row", "expected_row"),
        [
            (
                "compute_clusters",
                {"id": "cluster-1", "region": "us-east-1", "key": {"id": "fake-cluster-key"}},
                {"id": "cluster-1", "region": "us-east-1"},
            ),
            (
                "deployments",
                {
                    "id": "deploy-1",
                    "metadata": {"key": {"name": "kept"}},
                    "nodepools": [{"id": "pool-1", "compute_cluster": {"id": "c1", "key": {"id": "fake-key-1"}}}],
                    "deployment_nodepools": [
                        {
                            "compute_cluster": {"id": "c1", "key": {"id": "fake-key-2"}},
                            "nodepool": {"id": "pool-1", "compute_cluster": {"id": "c1", "key": {"id": "fake-key-3"}}},
                        }
                    ],
                },
                {
                    "id": "deploy-1",
                    "metadata": {"key": {"name": "kept"}},
                    "nodepools": [{"id": "pool-1", "compute_cluster": {"id": "c1"}}],
                    "deployment_nodepools": [
                        {"compute_cluster": {"id": "c1"}, "nodepool": {"id": "pool-1", "compute_cluster": {"id": "c1"}}}
                    ],
                },
            ),
        ],
    )
    def test_compute_cluster_keys_are_dropped(
        self,
        config: ClarifaiSourceConfig,
        manager: MagicMock,
        endpoint: str,
        row: dict[str, Any],
        expected_row: dict[str, Any],
    ) -> None:
        with requests_mock.Mocker() as http:
            http.get(
                USER_URL + endpoint,
                [
                    {"json": {"status": {"code": 10000}, endpoint: [row]}},
                    {"json": {"status": {"code": 10000}, endpoint: []}},
                ],
            )
            response = ClarifaiClient(config, 42, "v2").source(endpoint, "test-job", manager)
            rows = [item for page in cast(Iterable[list[dict[str, Any]]], response.items()) for item in page]
        assert rows == [expected_row]

    @pytest.mark.parametrize(
        ("http_status", "api_status", "message"),
        [
            (401, 11008, "401 Client Error"),
            (403, 11007, "403 Client Error"),
            (404, 11101, "404 Client Error"),
            (200, 11001, "Clarifai rejected the token"),
            (200, 11002, "Clarifai rejected the token"),
            (200, 11008, "Clarifai rejected the token"),
            (200, 11009, "Clarifai rejected the token"),
            (200, 11200, "Clarifai rejected the token"),
            (200, 11007, "The Clarifai token lacks permission"),
            (200, 11101, "Clarifai could not find the resource"),
            (200, 11000, "Clarifai account access is limited"),
            (200, 11004, "Clarifai account access is limited"),
            (200, 11006, "Clarifai account access is limited"),
        ],
    )
    def test_permanent_errors(
        self, config: ClarifaiSourceConfig, http_status: int, api_status: int, message: str
    ) -> None:
        result = self._driver(config).run(
            "models", [ScriptedResponse(status=http_status, json={"status": {"code": api_status}})]
        )
        assert isinstance(result.raised, (HTTPError, ValueError))
        assert message in str(result.raised)
        assert any(pattern in str(result.raised) for pattern in ClarifaiSource().get_non_retryable_errors())
        assert len(result.requests) == 1
        assert result.saved_states == []

    @pytest.mark.parametrize(
        ("http_status", "api_status"), [(200, 10030), (200, 11003), (200, 11005), (429, 11005), (503, 10020)]
    )
    def test_transient_errors_retry(self, config: ClarifaiSourceConfig, http_status: int, api_status: int) -> None:
        result = self._driver(config).run(
            "models", always(ScriptedResponse(status=http_status, json={"status": {"code": api_status}}))
        )
        assert isinstance(result.raised, RESTClientRetryableError)
        assert len(result.requests) == 5
        assert result.saved_states == []

    @pytest.mark.parametrize(
        "body", [{}, {"status": {"code": 10020}}, {"status": {"code": 10010}}, {"status": {"code": 99999}}]
    )
    def test_unsuccessful_response_is_not_empty_data(
        self, config: ClarifaiSourceConfig, body: dict[str, object]
    ) -> None:
        result = self._driver(config).run("models", [ScriptedResponse(json=body)])
        assert isinstance(result.raised, ValueError)
        assert "unsuccessful response" in str(result.raised)
        assert result.saved_states == []

    def test_redirect_is_not_followed(self, config: ClarifaiSourceConfig) -> None:
        result = self._driver(config).run(
            "models", [ScriptedResponse(status=302, headers={"Location": "https://other.example.com/"})]
        )
        assert isinstance(result.raised, ValueError)
        assert "redirect" in str(result.raised)
        assert len(result.requests) == 1


class TestClarifaiCredentials:
    @pytest.mark.parametrize(
        ("http_status", "api_status", "schema_name", "valid", "message"),
        [
            (200, 10000, None, True, None),
            (200, 10001, None, True, None),
            (200, 10002, "datasets", True, None),
            (401, 11008, None, False, "Clarifai rejected the token"),
            (403, 11007, None, True, None),
            (403, 11007, "datasets", False, "The Clarifai token lacks permission"),
            (200, 11008, None, False, "Clarifai rejected the token"),
            (200, 11007, None, True, None),
            (200, 11007, "datasets", False, "The Clarifai token lacks permission"),
            (404, 11101, None, False, "Clarifai could not find the resource"),
            (200, 10000, "model_versions", True, None),
            (200, 11007, "dataset_inputs", False, "The Clarifai token lacks permission"),
            (200, 10000, "pipeline_version_runs", True, None),
            (200, 10000, "apps", True, None),
        ],
    )
    def test_probe_status_mapping(
        self,
        config: ClarifaiSourceConfig,
        http_status: int,
        api_status: int,
        schema_name: str | None,
        valid: bool,
        message: str | None,
    ) -> None:
        # Fan-out tables have no parent ID at probe time, so the probe lists their parent.
        endpoint = {"model_versions": "models", "dataset_inputs": "datasets", "pipeline_version_runs": "pipelines"}.get(
            schema_name or "", schema_name or "models"
        )
        path = (
            "/v2/users/example-user/apps"
            if endpoint == "apps"
            else f"/v2/users/example-user/apps/example-app/{endpoint}"
        )
        with scripted_network(
            [ScriptedResponse(status=http_status, json={"status": {"code": api_status}, endpoint: []})]
        ) as network:
            result, error = ClarifaiSource().validate_credentials(config, 42, schema_name)
            assert result is valid
            assert error is None if message is None else message in (error or "")
            assert len(network.requests_log) == 1
            assert network.requests_log[0].path == path
            assert network.requests_log[0].param("page") == "1"
            assert network.requests_log[0].param("per_page") == "1"
            assert network.requests_log[0].headers["authorization"] == "Key fake-clarifai-pat"

    @pytest.mark.parametrize(
        "http_status,expected",
        [
            (400, HTTPError),
            (429, (False, "Couldn't reach Clarifai to check your credentials. Try again in a few minutes.")),
            (500, (False, "Couldn't reach Clarifai to check your credentials. Try again in a few minutes.")),
        ],
    )
    def test_probe_does_not_disguise_other_errors(
        self, config: ClarifaiSourceConfig, http_status: int, expected: type[Exception] | tuple[bool, str]
    ) -> None:
        with scripted_network(always(ScriptedResponse(status=http_status, json={"status": {"code": 10020}}))):
            if isinstance(expected, tuple):
                assert ClarifaiSource().validate_credentials(config, 42) == expected
            else:
                with pytest.raises(expected):
                    ClarifaiSource().validate_credentials(config, 42)

    @pytest.mark.parametrize(
        "host",
        [
            "http://example.com",
            "https://user:password@example.com",
            "https://example.com/path",
            "https://example.com?q=x",
            "https://example.com#x",
            "https://example.com:bad",
            "https://[bad",
            "https://example.com\\@other.example.com",
            "https://exa mple.com",
        ],
    )
    def test_rejects_invalid_host(self, config: ClarifaiSourceConfig, host: str) -> None:
        config.api_host = host
        with scripted_network([]) as network:
            valid, error = ClarifaiSource().validate_credentials(config, 42)
            assert not valid
            assert error is not None and "public HTTPS API host" in error
            assert network.requests_log == []

    @pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::1"])
    def test_rejects_internal_host(self, config: ClarifaiSourceConfig, address: str) -> None:
        config.api_host = "https://clarifai.example.com"
        with (
            requests_mock.Mocker() as http,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins.is_cloud",
                return_value=True,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins.get_instance_region",
                return_value="US",
            ),
            patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", (address, 443))]),
        ):
            valid, error = ClarifaiSource().validate_credentials(config, 42)
            assert not valid
            assert error is not None and "public HTTPS API host" in error
            assert http.call_count == 0

    @pytest.mark.parametrize("host", ["https://clarifai.example.com", "https://clarifai.example.com:8443/"])
    def test_custom_host(self, config: ClarifaiSourceConfig, host: str) -> None:
        config.api_host = host
        with scripted_network([ScriptedResponse(json={"status": {"code": 10000}})]) as network:
            assert ClarifaiSource().validate_credentials(config, 42) == (True, None)
            assert len(network.requests_log) == 1
            assert network.requests_log[0].url.startswith(
                host.rstrip("/") + "/v2/users/example-user/apps/example-app/models"
            )

    @pytest.mark.parametrize("field", ["user_id", "app_id"])
    @pytest.mark.parametrize("value", ["", "..", "../other", "user?query=yes"])
    def test_rejects_path_injection(self, config: ClarifaiSourceConfig, field: str, value: str) -> None:
        setattr(config, field, value)
        with scripted_network([]) as network:
            valid, error = ClarifaiSource().validate_credentials(config, 42)
            assert not valid
            assert error is not None and "valid Clarifai user ID" in error
            assert network.requests_log == []
