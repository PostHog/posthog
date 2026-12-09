from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

import pytest
from unittest.mock import MagicMock

from requests import HTTPError

from products.warehouse_sources.sources.checkmarx._config import CheckmarxSourceConfig
from products.warehouse_sources.sources.checkmarx.checkmarx import (
    AUTH_ERROR_PREFIX,
    CheckmarxAuth,
    CheckmarxAuthError,
    CheckmarxResumeConfig,
    CheckmarxRetryableError,
    _build_incremental_value,
    _result_id,
    get_region_hosts,
    validate_credentials,
)
from products.warehouse_sources.sources.checkmarx.settings import CHECKMARX_ENDPOINTS, ENDPOINTS
from products.warehouse_sources.sources.checkmarx.source import CheckmarxSource
from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    scripted_network,
)

TOKEN_PAYLOAD = {"access_token": "jwt-token", "expires_in": 1800}


def _response(status: int = 200, payload: Any = None, text: str = "") -> MagicMock:
    response = MagicMock()
    response.status_code = status
    response.ok = status < 400
    response.json.return_value = payload if payload is not None else {}
    response.text = text
    if status >= 400:
        response.raise_for_status.side_effect = HTTPError(
            f"{status} Client Error: Unauthorized for url: https://ast.checkmarx.net", response=response
        )
    else:
        response.raise_for_status.return_value = None
    return response


class FakeSession:
    """Routes POSTs to the token endpoint and GETs through a per-test handler."""

    def __init__(
        self,
        get_handler: Callable[[str, dict[str, Any]], MagicMock],
        token_response: MagicMock | None = None,
    ) -> None:
        self._get_handler = get_handler
        self._token_response = token_response or _response(payload=TOKEN_PAYLOAD)
        self.post_calls: list[tuple[str, dict[str, Any]]] = []
        self.get_calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def post(self, url: str, data: dict[str, Any] | None = None, timeout: Any = None) -> MagicMock:
        self.post_calls.append((url, data or {}))
        return self._token_response

    def get(
        self, url: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None, timeout: Any = None
    ) -> MagicMock:
        self.get_calls.append((url, params or {}, headers or {}))
        return self._get_handler(url, params or {})


class TestCheckmarx:
    @staticmethod
    def _driver() -> SourceDriver:
        return SourceDriver(
            CheckmarxSource(), CheckmarxSourceConfig(tenant_name="my-tenant", region="us", api_key="key")
        )

    @staticmethod
    def _token() -> ScriptedResponse:
        return ScriptedResponse(json=TOKEN_PAYLOAD)

    # ---- auth ----

    def test_auth_quotes_tenant_name_in_realm_url(self) -> None:
        session = FakeSession(lambda url, params: _response())
        auth = CheckmarxAuth(session, "https://iam.checkmarx.net", " my/tenant ", "key")  # type: ignore[arg-type]

        auth.get_token()

        url, _data = session.post_calls[0]
        assert url == "https://iam.checkmarx.net/auth/realms/my%2Ftenant/protocol/openid-connect/token"

    @pytest.mark.parametrize("status", [400, 401, 403, 404])
    def test_auth_error_statuses_raise_auth_error(self, status: int) -> None:
        token_response = _response(
            status=status, payload={"error": "invalid_grant", "error_description": "Token is not active"}
        )
        session = FakeSession(lambda url, params: _response(), token_response=token_response)
        auth = CheckmarxAuth(session, "https://iam.checkmarx.net", "my-tenant", "bad-key")  # type: ignore[arg-type]

        with pytest.raises(CheckmarxAuthError) as exc_info:
            auth.get_token()

        assert AUTH_ERROR_PREFIX in str(exc_info.value)
        assert "Token is not active" in str(exc_info.value)

    @pytest.mark.parametrize("status", [429, 500, 503])
    def test_auth_transient_statuses_raise_retryable_error(self, status: int) -> None:
        session = FakeSession(lambda url, params: _response(), token_response=_response(status=status))
        auth = CheckmarxAuth(session, "https://iam.checkmarx.net", "my-tenant", "key")  # type: ignore[arg-type]

        with pytest.raises(CheckmarxRetryableError):
            auth.get_token()

    # ---- region hosts ----

    def test_get_region_hosts_unknown_region(self) -> None:
        with pytest.raises(ValueError):
            get_region_hosts("mars")

    # ---- incremental value ----

    @pytest.mark.parametrize(
        ("endpoint", "value", "expected"),
        [
            ("scans", datetime(2026, 1, 15, 12, 30, tzinfo=UTC), "2026-01-15T12:30:00Z"),
            ("scans", date(2026, 1, 15), "2026-01-15T00:00:00Z"),
            # Fan-out endpoints subtract their 7-day safety lookback from the watermark.
            ("scan_results", datetime(2026, 1, 15, 12, 30, tzinfo=UTC), "2026-01-08T12:30:00Z"),
            ("scan_results_summary", date(2026, 1, 15), "2026-01-08T00:00:00Z"),
            ("api_security_risks", date(2026, 1, 15), "2026-01-08T00:00:00Z"),
            ("audit_events", datetime(2026, 1, 15, 12, 30, 5, 123456, tzinfo=UTC), "2026-01-15T12:30:05Z"),
        ],
    )
    def test_build_incremental_value(self, endpoint: str, value: Any, expected: str) -> None:
        assert _build_incremental_value(CHECKMARX_ENDPOINTS[endpoint], True, value) == expected

    # ---- result id ----

    def test_result_id_hashes_rows_without_identifiers(self) -> None:
        item = {"type": "kics", "severity": "HIGH"}
        first = _result_id(item)
        second = _result_id(dict(item))

        assert first.startswith("kics:")
        assert first == second
        assert _result_id({"type": "kics", "severity": "LOW"}) != first

    # ---- top-level pagination ----

    def test_get_rows_paginates_until_short_page(self) -> None:
        page_size = CHECKMARX_ENDPOINTS["projects"].page_size
        full_page = [{"id": f"p{i}"} for i in range(page_size)]
        short_page = [{"id": "last"}]
        result = self._driver().run(
            "projects",
            [
                self._token(),
                ScriptedResponse(json={"projects": full_page, "totalCount": page_size + 1}),
                ScriptedResponse(json={"projects": short_page, "totalCount": page_size + 1}),
            ],
        )

        assert result.raised is None
        assert result.paths[1:] == ["/api/projects", "/api/projects"]
        assert [len(batch) for batch in result.items] == [page_size, 1]
        assert result.params("offset")[1:] == ["0", str(page_size)]
        # State saved after the yielded full page, pointing at the next offset.
        assert result.saved_states == [CheckmarxResumeConfig(offset=page_size)]

    @pytest.mark.parametrize(
        ("should_use_incremental_field", "expects_from_date"),
        [(True, True), (False, False)],
    )
    def test_get_rows_scans_incremental_filter(
        self, should_use_incremental_field: bool, expects_from_date: bool
    ) -> None:
        result = self._driver().run(
            "scans",
            [
                self._token(),
                ScriptedResponse(json={"scans": [{"id": "s1", "createdAt": "2026-02-01T00:00:00Z"}], "totalCount": 1}),
            ],
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=datetime(2026, 1, 15, tzinfo=UTC) if should_use_incremental_field else None,
        )

        assert result.raised is None
        request = result.requests[1]
        if expects_from_date:
            assert request.param("from-date") == "2026-01-15T00:00:00Z"
        else:
            assert request.param("from-date") is None

    def test_get_rows_resumes_from_saved_offset(self) -> None:
        result = self._driver().run(
            "projects",
            [self._token(), ScriptedResponse(json={"projects": [{"id": "p1"}], "totalCount": 201})],
            resume_state=CheckmarxResumeConfig(offset=200),
        )

        assert result.raised is None
        assert result.params("offset")[1:] == ["200"]

    # ---- fan-out over scans ----

    def _fan_out_handler(
        self, results_by_scan: dict[str, list[dict[str, Any]]]
    ) -> Callable[[RecordedRequest], ScriptedResponse]:
        scans = [
            {"id": scan_id, "createdAt": f"2026-02-0{i + 1}T00:00:00Z"}
            for i, scan_id in enumerate(results_by_scan.keys())
        ]

        def handler(request: RecordedRequest) -> ScriptedResponse:
            if request.path.endswith("/token"):
                return self._token()
            if request.path == "/api/scans":
                return ScriptedResponse(json={"scans": scans, "totalCount": len(scans)})
            if request.path == "/api/results":
                return ScriptedResponse(
                    json={"results": results_by_scan[request.param("scan-id") or ""], "totalCount": 1}
                )
            if request.path == "/api/scan-summary":
                return ScriptedResponse(
                    json={"scansSummaries": [{"scanId": request.param("scan-ids")}], "totalCount": 1}
                )
            raise AssertionError(f"Unexpected URL: {request.url}")

        return handler

    def test_scan_results_incremental_applies_lookback_to_scan_enumeration(self) -> None:
        result = self._driver().run(
            "scan_results",
            self._fan_out_handler({"s1": [{"type": "sast", "id": "r1"}]}),
            should_use_incremental_field=True,
            db_incremental_field_last_value=datetime(2026, 1, 15, tzinfo=UTC),
        )

        assert result.raised is None
        scans_request = next(request for request in result.requests if request.path == "/api/scans")
        assert scans_request.param("from-date") == "2026-01-08T00:00:00Z"

    def test_scan_results_resumes_from_bookmarked_parent(self) -> None:
        handler = self._fan_out_handler(
            {
                "s1": [{"type": "sast", "id": "r1"}],
                "s2": [{"type": "sast", "id": "r2"}],
            }
        )
        result = self._driver().run(
            "scan_results", handler, resume_state=CheckmarxResumeConfig(offset=0, parent_id="s2")
        )

        assert result.raised is None
        assert [row["scan_id"] for row in result.rows] == ["s2"]
        requested_scan_ids = [request.param("scan-id") for request in result.requests if request.path == "/api/results"]
        assert requested_scan_ids == ["s2"]

    # ---- lookup endpoints ----

    @pytest.mark.parametrize(
        ("endpoint", "path", "values"),
        [
            ("result_states", "/api/lists/states", ["TO_VERIFY", "CONFIRMED"]),
            ("result_statuses", "/api/lists/statuses", ["NEW", "RECURRENT", "FIXED"]),
            ("result_severities", "/api/lists/severities", ["CRITICAL", "HIGH"]),
        ],
    )
    def test_lists_endpoints_wrap_bare_strings_and_skip_pagination(
        self, endpoint: str, path: str, values: list[str]
    ) -> None:
        result = self._driver().run(endpoint, [self._token(), ScriptedResponse(json=values)])

        assert result.raised is None
        assert result.items == [[{"value": value} for value in values]]
        # A single unpaginated request: sending offset/limit to these endpoints would be meaningless,
        # and the source must not checkpoint resume state for a collection it read in one go.
        assert result.paths[1:] == [path]
        assert result.requests[1].query == {}
        assert result.saved_states == []

    @pytest.mark.parametrize(
        ("endpoint", "path"),
        [("project_tags", "/api/projects/tags"), ("application_tags", "/api/applications/tags")],
    )
    def test_tag_endpoints_flatten_tag_map_into_key_value_rows(self, endpoint: str, path: str) -> None:
        tag_map = {"team": ["payments", "growth"], "pci": [""], "empty": []}
        result = self._driver().run(endpoint, [self._token(), ScriptedResponse(json=tag_map)])

        assert result.raised is None
        assert result.paths[1:] == [path]
        assert result.rows == [
            {"key": "team", "value": "payments"},
            {"key": "team", "value": "growth"},
            {"key": "pci", "value": ""},
            {"key": "empty", "value": ""},
        ]

    # ---- per-engine fan-out over scans ----

    @staticmethod
    def _engine_scans() -> list[dict[str, Any]]:
        return [
            {"id": "s-sast", "createdAt": "2026-02-01T00:00:00Z", "engines": ["sast", "sca"]},
            {"id": "s-sca", "createdAt": "2026-02-02T00:00:00Z", "engines": ["sca"]},
            {"id": "s-apisec", "createdAt": "2026-02-03T00:00:00Z", "engines": ["sast", "apisec"]},
            # No engines list: kept, so a scan is never dropped on a missing field.
            {"id": "s-unknown", "createdAt": "2026-02-04T00:00:00Z"},
        ]

    def test_sast_scan_metrics_requests_only_sast_scans_and_skips_404(self) -> None:
        def handler(request: RecordedRequest) -> ScriptedResponse:
            if request.path.endswith("/token"):
                return self._token()
            if request.path == "/api/scans":
                return ScriptedResponse(json={"scans": self._engine_scans(), "totalCount": 4})
            if request.path == "/api/sast-metadata/s-unknown/metrics":
                return ScriptedResponse(status=404, json={"message": "not found"})
            if request.path.startswith("/api/sast-metadata/"):
                scan_id = request.path.split("/")[3]
                return ScriptedResponse(json={"scanId": scan_id, "totalScannedLoc": 100})
            raise AssertionError(f"Unexpected URL: {request.url}")

        result = self._driver().run("sast_scan_metrics", handler)

        assert result.raised is None
        assert [path for path in result.paths if path.startswith("/api/sast-metadata/")] == [
            "/api/sast-metadata/s-sast/metrics",
            "/api/sast-metadata/s-apisec/metrics",
            "/api/sast-metadata/s-unknown/metrics",
        ]
        assert result.rows == [
            {
                "scanId": "s-sast",
                "totalScannedLoc": 100,
                "scan_id": "s-sast",
                "scan_created_at": "2026-02-01T00:00:00Z",
            },
            {
                "scanId": "s-apisec",
                "totalScannedLoc": 100,
                "scan_id": "s-apisec",
                "scan_created_at": "2026-02-03T00:00:00Z",
            },
        ]

    def test_sast_scan_metadata_sends_scan_id_as_query_param(self) -> None:
        def handler(request: RecordedRequest) -> ScriptedResponse:
            if request.path.endswith("/token"):
                return self._token()
            if request.path == "/api/scans":
                return ScriptedResponse(json={"scans": self._engine_scans()[:2], "totalCount": 2})
            if request.path == "/api/sast-metadata":
                scan_id = request.param("scan-ids")
                return ScriptedResponse(
                    json={"totalCount": 1, "scans": [{"scanId": scan_id, "loc": 10}], "missing": []}
                )
            raise AssertionError(f"Unexpected URL: {request.url}")

        result = self._driver().run("sast_scan_metadata", handler)

        assert result.raised is None
        assert [request.param("scan-ids") for request in result.requests if request.path == "/api/sast-metadata"] == [
            "s-sast"
        ]
        assert [(row["scan_id"], row["loc"]) for row in result.rows] == [("s-sast", 10)]

    def _risks_handler(self, pages: list[list[dict[str, Any]]]) -> Callable[[RecordedRequest], ScriptedResponse]:
        def handler(request: RecordedRequest) -> ScriptedResponse:
            if request.path.endswith("/token"):
                return self._token()
            if request.path == "/api/scans":
                return ScriptedResponse(json={"scans": self._engine_scans()[1:3], "totalCount": 2})
            if request.path == "/api/apisec/static/api/risks/s-apisec":
                page = int(request.param("page") or 0)
                return ScriptedResponse(
                    json={"entries": pages[page - 1], "has_next": page < len(pages), "total_pages": str(len(pages))}
                )
            raise AssertionError(f"Unexpected URL: {request.url}")

        return handler

    def test_api_security_risks_walks_pages_until_has_next_is_false(self) -> None:
        pages = [[{"risk_id": "r1", "scan_id": "s-apisec"}], [{"risk_id": "r2", "scan_id": "s-apisec"}]]
        result = self._driver().run("api_security_risks", self._risks_handler(pages))

        assert result.raised is None
        risk_requests = [request for request in result.requests if "/apisec/" in request.path]
        # The sca-only scan is never requested.
        assert [request.param("page") for request in risk_requests] == ["1", "2"]
        assert risk_requests[0].param("per_page") == str(CHECKMARX_ENDPOINTS["api_security_risks"].page_size)
        assert [row["risk_id"] for row in result.rows] == ["r1", "r2"]
        assert result.saved_states == [CheckmarxResumeConfig(offset=2, parent_id="s-apisec")]

    def test_api_security_risks_resumes_from_saved_page(self) -> None:
        pages = [[{"risk_id": "r1", "scan_id": "s-apisec"}], [{"risk_id": "r2", "scan_id": "s-apisec"}]]
        result = self._driver().run(
            "api_security_risks",
            self._risks_handler(pages),
            resume_state=CheckmarxResumeConfig(offset=2, parent_id="s-apisec"),
        )

        assert result.raised is None
        assert [request.param("page") for request in result.requests if "/apisec/" in request.path] == ["2"]
        assert [row["risk_id"] for row in result.rows] == ["r2"]

    # ---- audit events ----

    @pytest.mark.parametrize("should_use_incremental_field", [True, False])
    def test_audit_events_paginates_and_filters_on_start_date(self, should_use_incremental_field: bool) -> None:
        page_size = CHECKMARX_ENDPOINTS["audit_events"].page_size
        full_page = [{"eventID": f"e{i}"} for i in range(page_size)]
        result = self._driver().run(
            "audit_events",
            [
                self._token(),
                ScriptedResponse(json={"events": full_page}),
                ScriptedResponse(json={"events": [{"eventID": "last"}]}),
            ],
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=datetime(2026, 4, 1, tzinfo=UTC) if should_use_incremental_field else None,
        )

        assert result.raised is None
        assert result.paths[1:] == ["/api/audit-events", "/api/audit-events"]
        assert result.params("offset")[1:] == ["0", str(page_size)]
        expected_start = "2026-04-01T00:00:00Z" if should_use_incremental_field else None
        assert [request.param("startDate") for request in result.requests[1:]] == [expected_start, expected_start]

    # ---- fan-out over applications ----

    # ---- fan-out over projects ----

    def _changelog_handler(
        self, changes_by_project: dict[str, list[dict[str, Any]]]
    ) -> Callable[[RecordedRequest], ScriptedResponse]:
        projects = [
            {"id": project_id, "createdAt": f"2026-03-0{i + 1}T00:00:00Z"}
            for i, project_id in enumerate(changes_by_project)
        ]

        def handler(request: RecordedRequest) -> ScriptedResponse:
            if request.path.endswith("/token"):
                return self._token()
            if request.path == "/api/projects":
                return ScriptedResponse(json={"projects": projects, "totalCount": len(projects)})
            if request.path == "/api/sast-results-predicates/changelog":
                changes = changes_by_project[request.param("entityId") or ""]
                offset = int(request.param("offset") or 0)
                limit = int(request.param("limit") or 0)
                page = changes[offset : offset + limit]
                return ScriptedResponse(json={"results": page, "totalSimilarityIds": f"presenting x of {len(changes)}"})
            raise AssertionError(f"Unexpected URL: {request.url}")

        return handler

    def test_predicates_changelog_paginates_and_bookmarks_each_project(self) -> None:
        page_size = CHECKMARX_ENDPOINTS["sast_predicates_changelog"].page_size
        changes = [{"change": f"change {i}", "date": "2026-03-05T09:00:00Z"} for i in range(page_size + 1)]
        result = self._driver().run(
            "sast_predicates_changelog", self._changelog_handler({"proj-1": changes, "proj-2": []})
        )

        assert result.raised is None
        assert [len(batch) for batch in result.items] == [page_size, 1]
        assert [request.param("offset") for request in result.requests if request.path.endswith("/changelog")] == [
            "0",
            str(page_size),
            "0",
        ]
        assert result.saved_states == [
            CheckmarxResumeConfig(offset=page_size, parent_id="proj-1"),
            CheckmarxResumeConfig(offset=0, parent_id="proj-2"),
        ]

    @pytest.mark.parametrize(
        ("endpoint", "path", "id_param", "page_body", "expected_rows"),
        [
            (
                "project_branches",
                "/api/projects/branches",
                "project-id",
                lambda project_id: [f"{project_id}-main", f"{project_id}-dev"],
                lambda project_id: [{"branch": f"{project_id}-main"}, {"branch": f"{project_id}-dev"}],
            ),
            (
                "risks",
                "/api/risks/",
                "projectId",
                lambda project_id: {"metaData": {"totalResults": 1}, "risks": [{"id": f"{project_id}-r1"}]},
                lambda project_id: [{"id": f"{project_id}-r1"}],
            ),
        ],
    )
    def test_project_fan_out_requests_each_project_and_stamps_rows(
        self,
        endpoint: str,
        path: str,
        id_param: str,
        page_body: Callable[[str], Any],
        expected_rows: Callable[[str], list[dict[str, Any]]],
    ) -> None:
        projects = [
            {"id": "proj-1", "createdAt": "2026-03-01T00:00:00Z"},
            {"id": "proj-2", "createdAt": "2026-03-02T00:00:00Z"},
        ]

        def handler(request: RecordedRequest) -> ScriptedResponse:
            if request.path.endswith("/token"):
                return self._token()
            if request.path == "/api/projects":
                return ScriptedResponse(json={"projects": projects, "totalCount": len(projects)})
            if request.path == path:
                return ScriptedResponse(json=page_body(request.param(id_param) or ""))
            raise AssertionError(f"Unexpected URL: {request.url}")

        result = self._driver().run(endpoint, handler)

        assert result.raised is None
        assert [request.param(id_param) for request in result.requests if request.path == path] == ["proj-1", "proj-2"]
        assert result.rows == [
            {**row, "project_id": project["id"], "project_created_at": project["createdAt"]}
            for project in projects
            for row in expected_rows(project["id"])
        ]

    def test_project_last_scans_turns_map_into_rows_and_pages_on_key_count(self) -> None:
        page_size = CHECKMARX_ENDPOINTS["project_last_scans"].page_size
        # A project with no scan has a null value: it makes no row, but still counts toward a full page.
        full_page: dict[str, Any] = {
            f"proj-{i}": {"id": f"scan-{i}", "status": "Completed"} for i in range(page_size - 1)
        }
        full_page["proj-no-scan"] = None
        result = self._driver().run(
            "project_last_scans",
            [
                self._token(),
                ScriptedResponse(json=full_page),
                ScriptedResponse(json={"proj-last": {"id": "scan-last", "status": "Running"}}),
            ],
        )

        assert result.raised is None
        assert result.params("offset")[1:] == ["0", str(page_size)]
        assert len(result.rows) == page_size
        assert result.rows[0] == {"id": "scan-0", "status": "Completed", "project_id": "proj-0"}
        assert result.rows[-1] == {"id": "scan-last", "status": "Running", "project_id": "proj-last"}

    def test_policies_send_page_and_limit_and_stop_on_short_page(self) -> None:
        page_size = CHECKMARX_ENDPOINTS["policies"].page_size
        result = self._driver().run(
            "policies",
            [
                self._token(),
                ScriptedResponse(json={"policies": [{"id": i} for i in range(page_size)]}),
                ScriptedResponse(json={"policies": [{"id": page_size}]}),
            ],
        )

        assert result.raised is None
        policy_requests = result.requests[1:]
        assert [request.param("page") for request in policy_requests] == ["1", "2"]
        assert {request.param("limit") for request in policy_requests} == {str(page_size)}
        assert {request.param("per_page") for request in policy_requests} == {None}
        assert len(result.rows) == page_size + 1
        assert result.saved_states == [CheckmarxResumeConfig(offset=2)]

    def test_policy_evaluations_send_scan_and_project_id_per_scan(self) -> None:
        scans = [
            {"id": "s1", "projectId": "proj-1", "createdAt": "2026-02-01T00:00:00Z"},
            {"id": "s2", "projectId": "proj-2", "createdAt": "2026-02-02T00:00:00Z"},
        ]

        def handler(request: RecordedRequest) -> ScriptedResponse:
            if request.path.endswith("/token"):
                return self._token()
            if request.path == "/api/scans":
                return ScriptedResponse(json={"scans": scans, "totalCount": len(scans)})
            if request.path == "/api/policy_management_service_uri/evaluation":
                if request.param("scanId") == "s2":
                    return ScriptedResponse(status=404, json={"message": "not found"})
                return ScriptedResponse(json={"status": "COMPLETED", "breakBuild": True, "policies": []})
            raise AssertionError(f"Unexpected URL: {request.url}")

        result = self._driver().run("policy_evaluations", handler)

        assert result.raised is None
        evaluation_requests = [request for request in result.requests if request.path.endswith("/evaluation")]
        assert [(r.param("scanId"), r.param("astProjectId")) for r in evaluation_requests] == [
            ("s1", "proj-1"),
            ("s2", "proj-2"),
        ]
        assert result.rows == [
            {
                "status": "COMPLETED",
                "breakBuild": True,
                "policies": [],
                "scan_id": "s1",
                "scan_created_at": "2026-02-01T00:00:00Z",
            }
        ]

    def test_dast_scans_page_with_from_to_per_environment(self) -> None:
        page_size = CHECKMARX_ENDPOINTS["dast_scans"].page_size
        environments = [
            {"environmentId": "env-1", "created": "2026-01-01T00:00:00Z"},
            {"environmentId": "env-2", "created": "2026-01-02T00:00:00Z"},
        ]
        scans_by_environment = {
            "env-1": [{"scanId": f"d{i}", "environmentId": "env-1"} for i in range(page_size + 1)],
            "env-2": [],
        }

        def handler(request: RecordedRequest) -> ScriptedResponse:
            if request.path.endswith("/token"):
                return self._token()
            if request.path == "/api/dast/scans/environments":
                return ScriptedResponse(json={"environments": environments, "totalItems": len(environments)})
            if request.path == "/api/dast/scans/scans":
                start, end = int(request.param("from") or 0), int(request.param("to") or 0)
                scans = scans_by_environment[request.param("environmentId") or ""][start:end]
                return ScriptedResponse(json={"scans": scans, "totalScans": page_size + 1})
            raise AssertionError(f"Unexpected URL: {request.url}")

        result = self._driver().run("dast_scans", handler)

        assert result.raised is None
        scan_requests = [request for request in result.requests if request.path == "/api/dast/scans/scans"]
        assert [(r.param("environmentId"), r.param("from"), r.param("to")) for r in scan_requests] == [
            ("env-1", "0", str(page_size)),
            ("env-1", str(page_size), str(2 * page_size)),
            ("env-2", "0", str(page_size)),
        ]
        assert len(result.rows) == page_size + 1
        assert result.rows[-1] == {
            "scanId": f"d{page_size}",
            "environmentId": "env-1",
            "environment_id": "env-1",
            "environment_created_at": "2026-01-01T00:00:00Z",
        }

    # ---- validate_credentials ----

    @pytest.mark.parametrize(
        ("projects_status", "expected_valid"),
        [(200, True), (403, False)],
    )
    def test_validate_credentials_probes_projects(self, projects_status: int, expected_valid: bool) -> None:
        with scripted_network(
            [self._token(), ScriptedResponse(status=projects_status, json={"projects": []})]
        ) as network:
            valid, error = validate_credentials("my-tenant", "us", "key")

        assert [request.path for request in network.requests_log] == [
            "/auth/realms/my-tenant/protocol/openid-connect/token",
            "/api/projects",
        ]
        assert network.requests_log[1].param("offset") == "0"
        assert network.requests_log[1].param("limit") == "1"
        assert valid is expected_valid
        if expected_valid:
            assert error is None
        else:
            assert error is not None

    def test_validate_credentials_bad_api_key(self) -> None:
        with scripted_network([ScriptedResponse(status=401, json={"error": "invalid_grant"})]) as network:
            valid, error = validate_credentials("my-tenant", "us", "bad-key")

        assert [request.path for request in network.requests_log] == [
            "/auth/realms/my-tenant/protocol/openid-connect/token"
        ]
        assert valid is False
        assert error is not None
        assert AUTH_ERROR_PREFIX in error

    def test_validate_credentials_unknown_region(self) -> None:
        valid, error = validate_credentials("my-tenant", "mars", "key")

        assert valid is False
        assert error is not None
        assert "region" in error.lower()

    # ---- SourceResponse assembly ----

    @pytest.mark.parametrize("endpoint", ENDPOINTS)
    def test_checkmarx_source_response_shape(self, endpoint: str) -> None:
        config = CHECKMARX_ENDPOINTS[endpoint]
        result = self._driver().run(
            endpoint,
            # Only an unfanned scalar endpoint's first request returns a bare array; a fan-out's first
            # request lists its parents.
            [self._token(), ScriptedResponse(json=[] if config.scalar_row_field and not config.fan_out else {})],
        )
        assert result.raised is None
        response = result.response
        assert response is not None

        assert response.name == endpoint
        assert response.primary_keys == config.primary_keys
        assert response.sort_mode == (config.incremental_sort_mode if config.incremental_fields else "asc")
        if config.partition_key is None:
            # The lookup tables carry no datetime column, so there is nothing to partition on.
            assert response.partition_keys is None
            assert response.partition_mode is None
        else:
            assert response.partition_keys == [config.partition_key]
            assert response.partition_mode == "datetime"
