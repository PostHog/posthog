from datetime import UTC, date, datetime
from typing import Any

import pytest

from products.warehouse_sources.sources.bitrise._config import BitriseSourceConfig
from products.warehouse_sources.sources.bitrise.bitrise import (
    BitriseResumeConfig,
    _build_after_param,
    _to_unix_timestamp,
    validate_credentials,
)
from products.warehouse_sources.sources.bitrise.settings import BITRISE_ENDPOINTS, ENDPOINTS
from products.warehouse_sources.sources.bitrise.source import BitriseSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network


def _driver() -> SourceDriver:
    return SourceDriver(BitriseSource(), BitriseSourceConfig(api_token="token"))


def _response(body: Any, status_code: int = 200) -> ScriptedResponse:
    return ScriptedResponse(status=status_code, json=body)


class TestToUnixTimestamp:
    @pytest.mark.parametrize(
        "value, expected",
        [
            (datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), 1767323045),
            (datetime(2026, 1, 2, 3, 4, 5), 1767323045),
            (date(2026, 1, 2), 1767312000),
            ("2026-01-02T03:04:05Z", 1767323045),
            ("2026-01-02T03:04:05+00:00", 1767323045),
            (1767323045, 1767323045),
            ("not-a-date", None),
        ],
    )
    def test_conversion(self, value: Any, expected: int | None) -> None:
        assert _to_unix_timestamp(value) == expected


class TestBuildAfterParam:
    @pytest.mark.parametrize(
        "should_use_incremental_field, last_value",
        [
            (False, datetime(2026, 1, 2, tzinfo=UTC)),
            (True, None),
            (True, "garbage"),
        ],
    )
    def test_no_filter_when_not_incremental(self, should_use_incremental_field: bool, last_value: Any) -> None:
        assert _build_after_param(should_use_incremental_field, last_value) is None


class TestValidateCredentials:
    def test_valid_personal_access_token(self) -> None:
        with scripted_network([_response({"data": {}})]) as network:
            assert validate_credentials("token") is True

        # /me succeeded, no fallback probe needed.
        assert [request.path for request in network.requests_log] == ["/v0.1/me"]
        assert network.requests_log[0].headers["authorization"] == "token"

    def test_invalid_token(self) -> None:
        with scripted_network(
            [
                _response({"message": "Unauthorized"}, status_code=401),
                _response({"message": "Unauthorized"}, status_code=401),
            ]
        ) as network:
            assert validate_credentials("bad") is False

        assert [request.path for request in network.requests_log] == ["/v0.1/me", "/v0.1/apps"]
        assert network.requests_log[1].param("limit") == "1"
        assert all(request.headers["authorization"] == "bad" for request in network.requests_log)

    def test_swallows_exceptions(self) -> None:
        with scripted_network(always(ConnectionResetError("boom"))) as network:
            assert validate_credentials("token") is False

        assert {request.path for request in network.requests_log} == {"/v0.1/me"}


class TestFlatCursorListings:
    @pytest.mark.parametrize(
        "endpoint, path",
        [
            ("apps", "/v0.1/apps"),
            ("activities", "/v0.1/me/activities"),
        ],
    )
    def test_paginates_via_next_anchor_and_saves_state(self, endpoint: str, path: str) -> None:
        result = _driver().run(
            endpoint,
            [
                _response({"data": [{"slug": "row1"}], "paging": {"next": "anchor1"}}),
                _response({"data": [{"slug": "row2"}], "paging": {}}),
            ],
        )

        assert result.raised is None
        assert [row["slug"] for row in result.rows] == ["row1", "row2"]
        assert result.paths == [path, path]
        assert result.params("limit") == ["50", "50"]
        # The second page carries the anchor returned by the first.
        assert result.params("next") == [None, "anchor1"]
        # State saved once, after the first page yielded and only while more pages remain.
        assert result.saved_states == [BitriseResumeConfig(next="anchor1")]

    def test_resumes_from_saved_anchor(self) -> None:
        result = _driver().run(
            "apps",
            [_response({"data": [{"slug": "app3"}], "paging": {}})],
            resume_state=BitriseResumeConfig(next="anchor2"),
        )

        assert result.raised is None
        assert [row["slug"] for row in result.rows] == ["app3"]
        assert result.params("next") == ["anchor2"]


class TestBuilds:
    def test_fans_out_over_apps_and_injects_app_slug(self) -> None:
        result = _driver().run(
            "builds",
            [
                _response({"data": [{"slug": "app1"}, {"slug": "app2"}], "paging": {}}),
                _response({"data": [{"slug": "b1", "triggered_at": "2026-01-01T00:00:00Z"}], "paging": {}}),
                _response({"data": [{"slug": "b2", "triggered_at": "2026-01-02T00:00:00Z"}], "paging": {}}),
            ],
        )

        assert result.raised is None
        assert [(row["slug"], row["app_slug"]) for row in result.rows] == [("b1", "app1"), ("b2", "app2")]
        assert result.paths[1:] == ["/v0.1/apps/app1/builds", "/v0.1/apps/app2/builds"]
        # The parent app slug binds the path, not the query string.
        assert result.requests[1].param("sort_by") == "created_at"
        assert result.requests[1].param("app_slug") is None

    def test_resumes_from_bookmarked_app(self) -> None:
        result = _driver().run(
            "builds",
            [
                _response({"data": [{"slug": "app1"}, {"slug": "app2"}], "paging": {}}),
                _response({"data": [{"slug": "b9"}], "paging": {}}),
            ],
            resume_state=BitriseResumeConfig(
                fanout_state={
                    "completed": ["/apps/app1/builds"],
                    "current": "/apps/app2/builds",
                    "child_state": {"cursor": "page3"},
                }
            ),
        )

        # app1 is skipped entirely; app2 resumes from its saved page anchor.
        assert result.raised is None
        assert [(row["slug"], row["app_slug"]) for row in result.rows] == [("b9", "app2")]
        assert result.paths == ["/v0.1/apps", "/v0.1/apps/app2/builds"]
        assert result.requests[1].param("next") == "page3"


class TestPipelines:
    def test_fans_out_over_apps_and_injects_app_slug(self) -> None:
        result = _driver().run(
            "pipelines",
            [
                _response({"data": [{"slug": "app1"}], "paging": {}}),
                _response({"data": [{"slug": "p1", "triggered_at": "2026-01-01T00:00:00Z"}], "paging": {}}),
            ],
        )

        assert result.raised is None
        assert [(row["slug"], row["app_slug"]) for row in result.rows] == [("p1", "app1")]
        assert result.paths[1] == "/v0.1/apps/app1/pipelines"

    def test_incremental_passes_an_rfc3339_after_param(self) -> None:
        result = _driver().run(
            "pipelines",
            [
                _response({"data": [{"slug": "app1"}], "paging": {}}),
                _response({"data": [], "paging": {}}),
            ],
            incremental_field="triggered_at",
            db_incremental_field_last_value=datetime(2026, 1, 2, tzinfo=UTC),
        )

        # Unlike builds, the pipelines filter is a date string rather than a Unix timestamp.
        assert result.raised is None
        assert result.requests[1].param("after") == "2026-01-01T00:00:00Z"


class TestBranches:
    def test_maps_branch_names_to_rows(self) -> None:
        result = _driver().run(
            "branches",
            [
                _response({"data": [{"slug": "app1"}], "paging": {}}),
                _response({"data": ["main", "release/1.0"]}),
            ],
        )

        assert result.raised is None
        assert result.rows == [
            {"app_slug": "app1", "branch": "main"},
            {"app_slug": "app1", "branch": "release/1.0"},
        ]
        assert result.paths[1] == "/v0.1/apps/app1/branches"


class TestSinglePageAppChildren:
    @pytest.mark.parametrize(
        "endpoint, path, expected_limit, list_key",
        [
            ("archived_builds", "/v0.1/apps/{app}/archived-builds", "1000", "data"),
            ("build_requests", "/v0.1/apps/{app}/build-requests", None, "data"),
            ("test_devices", "/v0.1/apps/{app}/test-devices", None, "data"),
            # The quarantined tests listing wraps its rows in its own key, not `data`.
            ("quarantined_tests", "/v0.1/apps/{app}/quarantined-tests", None, "quarantined_tests"),
        ],
    )
    def test_fans_out_over_apps_with_one_request_per_app(
        self, endpoint: str, path: str, expected_limit: str | None, list_key: str
    ) -> None:
        result = _driver().run(
            endpoint,
            [
                _response({"data": [{"slug": "app1"}, {"slug": "app2"}, {"slug": "gone"}], "paging": {}}),
                # A paging anchor must not trigger a second request: the endpoint takes no anchor param.
                _response({list_key: [{"slug": "r1"}], "paging": {"next": "ignored"}}),
                _response({list_key: [{"slug": "r2"}, {"slug": "r3"}]}),
                # An app deleted between enumeration and its fetch must not fail the sync.
                _response({"message": "Not Found"}, status_code=404),
            ],
        )

        assert result.raised is None
        assert [(row["slug"], row["app_slug"]) for row in result.rows] == [
            ("r1", "app1"),
            ("r2", "app2"),
            ("r3", "app2"),
        ]
        assert result.paths[1:] == [path.format(app=app) for app in ("app1", "app2", "gone")]
        assert [request.param("limit") for request in result.requests[1:]] == [expected_limit] * 3
        assert all(request.param("app_slug") is None for request in result.requests[1:])


class TestAvailableStacks:
    @pytest.mark.parametrize(
        "body, expected_rows",
        [
            (
                {
                    "linux-docker-android-22.04": {
                        "id": "linux-docker-android-22.04",
                        "os": "linux",
                        "status": "stable",
                    },
                    "osx-xcode-16.0.x": {"id": "osx-xcode-16.0.x", "os": "macos", "removal-date": "2027-01-01"},
                },
                [
                    {"id": "linux-docker-android-22.04", "os": "linux", "status": "stable"},
                    {"id": "osx-xcode-16.0.x", "os": "macos", "removal-date": "2027-01-01"},
                ],
            ),
            # The map key stands in for a missing or empty `id`.
            (
                {"osx-xcode-edge": {"title": "Xcode edge"}, "linux-edge": {"id": "", "os": "linux"}},
                [{"title": "Xcode edge", "id": "osx-xcode-edge"}, {"id": "linux-edge", "os": "linux"}],
            ),
            # Non-object values are not stacks.
            ({"osx-xcode-16.0.x": {"id": "osx-xcode-16.0.x"}, "note": "x"}, [{"id": "osx-xcode-16.0.x"}]),
            ({}, []),
        ],
    )
    def test_explodes_stack_map_into_rows(self, body: dict[str, Any], expected_rows: list[dict[str, Any]]) -> None:
        result = _driver().run("available_stacks", [_response(body)])

        assert result.raised is None
        assert result.rows == expected_rows
        assert result.paths == ["/v0.1/available-stacks"]


class TestOrganizationChildren:
    @pytest.mark.parametrize(
        "endpoint, listing",
        [
            ("organization_members", "members"),
            ("organization_groups", "groups"),
        ],
    )
    def test_fans_out_over_organizations_and_injects_org_slug(self, endpoint: str, listing: str) -> None:
        result = _driver().run(
            endpoint,
            [
                _response({"data": [{"slug": "org1"}, {"slug": "org2"}, {"slug": "gone"}]}),
                # The per-organization listings answer with a bare array, not a data envelope.
                _response([{"slug": "x1", "name": "first"}]),
                _response([{"slug": "x2", "name": "second"}]),
                _response({"message": "Not Found"}, status_code=404),
            ],
        )

        assert result.raised is None
        assert [(row["slug"], row["org_slug"]) for row in result.rows] == [("x1", "org1"), ("x2", "org2")]
        assert result.paths[1:] == [f"/v0.1/organizations/{org}/{listing}" for org in ("org1", "org2", "gone")]


class TestArtifacts:
    def test_fans_out_over_builds_and_injects_parent_identifiers(self) -> None:
        result = _driver().run(
            "artifacts",
            [
                _response({"data": [{"slug": "app1"}], "paging": {}}),
                _response({"data": [{"slug": "b1", "triggered_at": "2026-01-01T00:00:00Z"}], "paging": {}}),
                _response({"data": [{"slug": "art1", "title": "app.ipa"}], "paging": {}}),
            ],
        )

        assert result.raised is None
        assert result.rows == [
            {
                "slug": "art1",
                "title": "app.ipa",
                "app_slug": "app1",
                "build_slug": "b1",
                "build_triggered_at": "2026-01-01T00:00:00Z",
            }
        ]
        assert result.paths[2] == "/v0.1/apps/app1/builds/b1/artifacts"

    @pytest.mark.parametrize("endpoint", ["artifacts", "build_test_results"])
    def test_incremental_filters_parent_builds(self, endpoint: str) -> None:
        result = _driver().run(
            endpoint,
            [
                _response({"data": [{"slug": "app1"}], "paging": {}}),
                _response({"data": [], "paging": {}}),
            ],
            incremental_field="build_triggered_at",
            db_incremental_field_last_value=datetime(2026, 1, 2, tzinfo=UTC),
        )

        # The after filter is applied at the parent builds level, not the per-build listing.
        assert result.raised is None
        assert result.requests[1].param("after") == str(1767225600)


def _case(name: str, **fields: Any) -> dict[str, Any]:
    return {"name": name, "status": "passed", **fields}


class TestBuildTestResults:
    @pytest.mark.parametrize(
        "body, expected",
        [
            (
                {
                    "test_suites": [
                        {
                            "name": "Unit",
                            "test_count": 3,
                            "test_cases": [
                                _case("test_a", flaky=True),
                                # Two cases may share a name; the index keeps them apart.
                                _case("test_a", status="failed", message="boom"),
                            ],
                            "test_suites": [{"name": "Nested", "test_cases": [_case("test_b")]}],
                        },
                        {"name": "UI", "test_cases": [_case("test_c", test_suites=["Legacy"])]},
                    ]
                },
                [
                    ("test_a", ["Unit"], 0, "passed", None),
                    ("test_a", ["Unit"], 1, "failed", None),
                    ("test_b", ["Unit", "Nested"], 2, "passed", None),
                    # The case's own `test_suites` stays apart from the path PostHog adds.
                    ("test_c", ["UI"], 3, "passed", ["Legacy"]),
                ],
            ),
            ({"test_suites": [{"name": "Empty", "test_cases": None, "test_suites": None}]}, []),
            ({"test_suites": []}, []),
            ({}, []),
        ],
    )
    def test_explodes_suite_tree_into_test_case_rows(
        self, body: dict[str, Any], expected: list[tuple[Any, ...]]
    ) -> None:
        result = _driver().run(
            "build_test_results",
            [
                _response({"data": [{"slug": "app1"}], "paging": {}}),
                _response({"data": [{"slug": "b1", "triggered_at": "2026-01-01T00:00:00Z"}], "paging": {}}),
                _response(body),
            ],
        )

        assert result.raised is None
        assert [
            (row["name"], row["test_suite_path"], row["test_case_index"], row["status"], row.get("test_suites"))
            for row in result.rows
        ] == expected
        assert all(
            (row["app_slug"], row["build_slug"], row["build_triggered_at"]) == ("app1", "b1", "2026-01-01T00:00:00Z")
            for row in result.rows
        )
        assert not any(key.startswith("_builds_") for row in result.rows for key in row)
        assert result.paths[2] == "/v0.1/apps/app1/builds/b1/test-results"
        assert result.requests[2].param("sort_by") == "name"

    @pytest.mark.parametrize(
        "status_code, message",
        [
            (400, "Build is not finished yet"),
            (404, "Not Found"),
        ],
    )
    def test_skips_builds_without_readable_results(self, status_code: int, message: str) -> None:
        result = _driver().run(
            "build_test_results",
            [
                _response({"data": [{"slug": "app1"}], "paging": {}}),
                _response(
                    {
                        "data": [
                            {"slug": "running", "triggered_at": "2026-01-02T00:00:00Z"},
                            {"slug": "done", "triggered_at": "2026-01-01T00:00:00Z"},
                        ],
                        "paging": {},
                    }
                ),
                _response({"message": message}, status_code=status_code),
                _response({"test_suites": [{"name": "Unit", "test_cases": [_case("test_a")]}]}),
            ],
        )

        assert result.raised is None
        assert [(row["build_slug"], row["name"]) for row in result.rows] == [("done", "test_a")]


class TestUnknownEndpoint:
    def test_raises_value_error(self) -> None:
        result = _driver().run("nope", [])
        assert isinstance(result.raised, ValueError)


class TestSourceResponse:
    @pytest.mark.parametrize("endpoint", list(ENDPOINTS))
    def test_response_metadata_per_endpoint(self, endpoint: str) -> None:
        config = BITRISE_ENDPOINTS[endpoint]
        result = _driver().run(endpoint, [])
        response = result.response

        assert response is not None
        assert response.name == endpoint
        assert response.primary_keys == config.primary_keys
        # Fan-out + newest-first ordering: the watermark must only persist at job end.
        assert response.sort_mode == "desc"
        if config.partition_key:
            assert response.partition_mode == "datetime"
            assert response.partition_keys == [config.partition_key]
        else:
            assert response.partition_mode is None
