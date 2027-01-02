from datetime import UTC, datetime
from typing import Any, Optional

from parameterized import parameterized
from requests.exceptions import HTTPError

from products.warehouse_sources.sources.gitbook._config import GitBookSourceConfig
from products.warehouse_sources.sources.gitbook.gitbook import (
    GITBOOK_BASE_URL,
    MAX_CHANGES_PER_REQUEST,
    PAGE_SIZE,
    GitBookResumeConfig,
    validate_credentials,
)
from products.warehouse_sources.sources.gitbook.settings import ENDPOINTS, GITBOOK_ENDPOINTS
from products.warehouse_sources.sources.gitbook.source import GitBookSource
from products.warehouse_sources.sources.sdk.testing import (
    ScriptedResponse,
    SourceDriver,
    always,
    route,
    scripted_network,
)


def _driver() -> SourceDriver:
    return SourceDriver(GitBookSource(), GitBookSourceConfig(api_token="gb-token"))


def _page(items: list[dict[str, Any]], *, next_page: str | None = None) -> ScriptedResponse:
    body: dict[str, Any] = {"items": items}
    if next_page is not None:
        body["next"] = {"page": next_page}
    return ScriptedResponse(json=body)


class TestTopLevel:
    def test_resumes_from_saved_page_token(self) -> None:
        result = _driver().run(
            "organizations", [_page([{"id": "org2"}])], resume_state=GitBookResumeConfig(next_page="tok2")
        )
        assert result.raised is None
        assert result.rows == [{"id": "org2"}]
        assert result.params("page") == ["tok2"]

    @parameterized.expand(
        [
            ("first_page", None, {"limit": PAGE_SIZE}),
            ("later_page", "tok2", {"limit": PAGE_SIZE, "page": "tok2"}),
        ]
    )
    def test_request_params_carry_limit_and_page_token(
        self, _name: str, page: Optional[str], expected: dict[str, Any]
    ) -> None:
        result = _driver().run("organizations", [_page([{"id": "org1"}], next_page="tok2"), _page([{"id": "org2"}])])
        assert result.raised is None
        request = result.requests[0 if page is None else 1]
        assert request.url.partition("?")[0] == f"{GITBOOK_BASE_URL}/orgs"
        assert request.path == "/v1/orgs"
        assert request.query == {key: (str(value),) for key, value in expected.items()}


class TestFanOut:
    def test_org_fanout_injects_parent_id_into_rows(self) -> None:
        result = _driver().run(
            "members",
            route(
                {
                    "/orgs": [_page([{"id": "org1"}, {"id": "org2"}])],
                    "/orgs/org1/members": [_page([{"id": "user1"}])],
                    "/orgs/org2/members": [_page([{"id": "user1"}, {"id": "user2"}])],
                }
            ),
        )
        assert result.raised is None
        # The same user id in two orgs stays distinguishable via the injected organization_id.
        assert result.rows == [
            {"id": "user1", "organization_id": "org1"},
            {"id": "user1", "organization_id": "org2"},
            {"id": "user2", "organization_id": "org2"},
        ]

    def test_spaces_rows_keep_api_shape_without_injection(self) -> None:
        result = _driver().run(
            "spaces",
            route(
                {
                    "/orgs": [_page([{"id": "org1"}])],
                    "/orgs/org1/spaces": [_page([{"id": "sp1", "organization": "org1"}])],
                }
            ),
        )
        assert result.raised is None
        assert result.rows == [{"id": "sp1", "organization": "org1"}]

    def test_pages_tree_is_flattened_with_parent_links(self) -> None:
        tree = {
            "pages": [
                {
                    "id": "p1",
                    "type": "document",
                    "pages": [{"id": "p1a", "type": "document", "pages": [{"id": "p1a1", "type": "link"}]}],
                },
                {"id": "g1", "type": "group", "pages": [{"id": "p2", "type": "document", "pages": []}]},
            ]
        }
        result = _driver().run(
            "pages",
            route(
                {
                    "/orgs": [_page([{"id": "org1"}])],
                    "/orgs/org1/spaces": [_page([{"id": "sp1"}])],
                    "/spaces/sp1/content/pages": [ScriptedResponse(json=tree)],
                }
            ),
        )
        assert result.raised is None
        assert result.rows == [
            {"id": "p1", "type": "document", "space_id": "sp1", "parent_page_id": None},
            {"id": "p1a", "type": "document", "space_id": "sp1", "parent_page_id": "p1"},
            {"id": "p1a1", "type": "link", "space_id": "sp1", "parent_page_id": "p1a"},
            {"id": "g1", "type": "group", "space_id": "sp1", "parent_page_id": None},
            {"id": "p2", "type": "document", "space_id": "sp1", "parent_page_id": "g1"},
        ]
        # The pages endpoint is not paginated, so it gets no `limit`.
        assert result.requests[-1].url == f"{GITBOOK_BASE_URL}/spaces/sp1/content/pages"
        assert result.requests[-1].path == "/v1/spaces/sp1/content/pages"
        assert result.requests[-1].query == {}

    @parameterized.expand(
        [
            (
                "site_questions",
                "sites",
                "/orgs/{org}/sites/{parent}/questions",
                "site_id",
                {"id": "q1"},
                {"id": "q1"},
            ),
            (
                "site_scans",
                "sites",
                "/orgs/{org}/sites/{parent}/scans",
                "site_id",
                {"id": "scan1", "status": "done"},
                {"id": "scan1", "status": "done"},
            ),
            (
                "site_spaces",
                "sites",
                "/orgs/{org}/sites/{parent}/site-spaces",
                "site_id",
                {"id": "ss1", "space": {"id": "sp1", "title": "Docs"}},
                {"id": "ss1", "space": {"id": "sp1", "title": "Docs"}, "space_id": "sp1"},
            ),
            (
                "team_members",
                "teams",
                "/orgs/{org}/teams/{parent}/members",
                "team_id",
                {"organization": {"id": "membership1", "user": {"id": "user1"}}, "team": {"role": "member"}},
                {
                    "organization": {"id": "membership1", "user": {"id": "user1"}},
                    "team": {"role": "member"},
                    "user_id": "user1",
                },
            ),
        ]
    )
    def test_org_nested_fanout_binds_and_injects_both_parent_ids(
        self,
        endpoint: str,
        parent_segment: str,
        child_path: str,
        parent_key: str,
        api_row: dict[str, Any],
        expected_row: dict[str, Any],
    ) -> None:
        result = _driver().run(
            endpoint,
            route(
                {
                    "/orgs": [_page([{"id": "org1"}, {"id": "org2"}])],
                    f"/orgs/org1/{parent_segment}": [_page([{"id": "x1"}])],
                    f"/orgs/org2/{parent_segment}": [_page([{"id": "x1"}])],
                    child_path.format(org="org1", parent="x1"): [_page([dict(api_row)])],
                    child_path.format(org="org2", parent="x1"): [_page([dict(api_row)])],
                }
            ),
        )
        assert result.raised is None
        # The same child id under two organizations stays distinguishable via organization_id.
        assert result.rows == [
            {**expected_row, "organization_id": "org1", parent_key: "x1"},
            {**expected_row, "organization_id": "org2", parent_key: "x1"},
        ]

    @parameterized.expand(
        [
            (f"{endpoint}_{name}", endpoint, segment, cursor, param, incremental, last_value, expected)
            for endpoint, segment, cursor, param in [
                ("site_answers", "answers", "createdAt", "from"),
                ("site_findings", "findings", "updatedAt", "updatedAfter"),
            ]
            for name, incremental, last_value, expected in [
                ("incremental", True, datetime(2026, 5, 1, 12, 30, 15, 250000, tzinfo=UTC), "2026-05-01T12:30:15Z"),
                ("incremental_first_sync", True, None, "1970-01-01T00:00:00Z"),
                ("full_refresh", False, datetime(2026, 5, 1, tzinfo=UTC), None),
            ]
        ]
    )
    def test_site_children_filter_on_watermark_only_when_incremental(
        self,
        _name: str,
        endpoint: str,
        segment: str,
        cursor: str,
        param: str,
        incremental: bool,
        last_value: Optional[datetime],
        expected_param: Optional[str],
    ) -> None:
        child = f"/v1/orgs/org1/sites/s1/{segment}"
        result = _driver().run(
            endpoint,
            route(
                {
                    "/orgs": [_page([{"id": "org1"}])],
                    "/orgs/org1/sites": [_page([{"id": "s1"}])],
                    child: [_page([{"id": "a1"}], next_page="tok2"), _page([{"id": "a2"}])],
                }
            ),
            should_use_incremental_field=incremental,
            db_incremental_field_last_value=last_value,
            incremental_field=cursor if incremental else None,
        )
        assert result.raised is None
        assert [row["id"] for row in result.rows] == ["a1", "a2"]
        child_requests = [request for request in result.requests if request.path == child]
        assert len(child_requests) == 2
        # The watermark filter stays on every page, not just the first.
        assert all(request.param(param) == expected_param for request in child_requests)

    @parameterized.expand(
        [
            (
                "change_request_reviews",
                "reviews",
                _page(
                    [
                        {
                            "id": "r1",
                            "status": "approved",
                            "comment": {"body": {"document": {"meta": {"token": "content-token"}, "nodes": []}}},
                        }
                    ]
                ),
                [{"id": "r1", "status": "approved", "comment": {"body": {"document": {"meta": {}, "nodes": []}}}}],
                {"limit": str(PAGE_SIZE), "format": "markdown"},
            ),
            (
                "change_request_changes",
                "changes",
                ScriptedResponse(
                    json={
                        "changes": [
                            {"type": "page_edited", "page": {"id": "p1"}},
                            {
                                "type": "file_edited",
                                "file": {"id": "f1", "downloadURL": "https://files.example.com/f1"},
                                "attributes": {
                                    "downloadURL": {"before": "https://a.example.com", "after": "https://b.example.com"}
                                },
                            },
                            {"type": "reusable_content_deleted", "reusableContent": {"id": "rc1"}},
                            {"type": "tag_created", "tag": {"slug": "beta"}},
                            {"type": "variables_edited", "variables": {}},
                            {"type": "future_change", "thing": {"key": "a"}},
                            {"type": "future_change", "thing": {"key": "b"}},
                        ],
                        "more": 0,
                    }
                ),
                [
                    {"type": "page_edited", "page": {"id": "p1"}, "subject_id": "p1", "omitted_changes": 0},
                    {
                        "type": "file_edited",
                        "file": {"id": "f1"},
                        "attributes": {},
                        "subject_id": "f1",
                        "omitted_changes": 0,
                    },
                    {
                        "type": "reusable_content_deleted",
                        "reusableContent": {"id": "rc1"},
                        "subject_id": "rc1",
                        "omitted_changes": 0,
                    },
                    {"type": "tag_created", "tag": {"slug": "beta"}, "subject_id": "beta", "omitted_changes": 0},
                    {"type": "variables_edited", "variables": {}, "subject_id": "variables", "omitted_changes": 0},
                ],
                # The changes endpoint returns 10 changes unless a larger limit is sent.
                {"limit": "1000", "format": None},
            ),
        ]
    )
    def test_change_request_fanout_covers_every_status_and_binds_space_and_id(
        self,
        endpoint: str,
        segment: str,
        child_response: ScriptedResponse,
        expected_rows: list[dict[str, Any]],
        expected_params: dict[str, Optional[str]],
    ) -> None:
        result = _driver().run(
            endpoint,
            route(
                {
                    "/orgs": [_page([{"id": "org1"}])],
                    "/orgs/org1/change-requests": [_page([{"id": "cr1", "space": "sp1", "status": "merged"}])],
                    f"/spaces/sp1/change-requests/cr1/{segment}": [child_response],
                }
            ),
        )
        assert result.raised is None
        known_rows = [row for row in result.rows if row.get("type") != "future_change"]
        assert known_rows == [{**row, "space_id": "sp1", "change_request_id": "cr1"} for row in expected_rows]
        # Unknown change types still get distinct, non-null key values.
        unknown_ids = [row["subject_id"] for row in result.rows if row.get("type") == "future_change"]
        assert len(unknown_ids) == (2 if endpoint == "change_request_changes" else 0)
        assert None not in unknown_ids and len(set(unknown_ids)) == len(unknown_ids)
        list_request = next(r for r in result.requests if r.path == "/v1/orgs/org1/change-requests")
        # By default the API lists only open change requests that did not come from site findings.
        assert list_request.query["status"] == ("draft", "open", "archived", "merged")
        assert list_request.param("finding") == "all"
        child_request = result.requests[-1]
        assert child_request.path == f"/v1/spaces/sp1/change-requests/cr1/{segment}"
        assert {name: child_request.param(name) for name in expected_params} == expected_params

    @parameterized.expand(
        [
            ("retry_returns_every_change", 0, ["p1", "p2", "p3", "p4"]),
            ("still_truncated_after_retry", 2, ["p1", "p2"]),
        ]
    )
    def test_truncated_change_request_diff_is_retried_then_flagged(
        self, _name: str, still_omitted: int, retry_page_ids: list[str]
    ) -> None:
        def changes(page_ids: list[str], more: int) -> ScriptedResponse:
            return ScriptedResponse(
                json={"changes": [{"type": "page_created", "page": {"id": pid}} for pid in page_ids], "more": more}
            )

        result = _driver().run(
            "change_request_changes",
            route(
                {
                    "/orgs": [_page([{"id": "org1"}])],
                    "/orgs/org1/change-requests": [
                        _page([{"id": "cr1", "space": "sp1"}, {"id": "cr2", "space": "sp1"}])
                    ],
                    "/spaces/sp1/change-requests/cr1/changes": [
                        changes(["p1", "p2"], 2),
                        changes(retry_page_ids, still_omitted),
                    ],
                    "/spaces/sp1/change-requests/cr2/changes": [changes(["q1"], 0)],
                }
            ),
        )
        assert result.raised is None
        # The truncated first response loads nothing; the retry asks for every change.
        assert [(row["change_request_id"], row["subject_id"], row["omitted_changes"]) for row in result.rows] == [
            *[("cr1", pid, still_omitted) for pid in retry_page_ids],
            ("cr2", "q1", 0),
        ]
        cr1_requests = [r for r in result.requests if r.path == "/v1/spaces/sp1/change-requests/cr1/changes"]
        assert [r.param("limit") for r in cr1_requests] == ["1000", "4"]

    def test_diff_above_the_retry_ceiling_keeps_the_first_response(self) -> None:
        more = MAX_CHANGES_PER_REQUEST
        result = _driver().run(
            "change_request_changes",
            route(
                {
                    "/orgs": [_page([{"id": "org1"}])],
                    "/orgs/org1/change-requests": [_page([{"id": "cr1", "space": "sp1"}])],
                    "/spaces/sp1/change-requests/cr1/changes": [
                        ScriptedResponse(
                            json={"changes": [{"type": "page_created", "page": {"id": "p1"}}], "more": more}
                        )
                    ],
                }
            ),
        )
        assert result.raised is None
        assert [(row["subject_id"], row["omitted_changes"]) for row in result.rows] == [("p1", more)]
        assert [r.path for r in result.requests].count("/v1/spaces/sp1/change-requests/cr1/changes") == 1

    def test_files_rows_drop_download_url(self) -> None:
        result = _driver().run(
            "files",
            route(
                {
                    "/orgs": [_page([{"id": "org1"}])],
                    "/orgs/org1/spaces": [_page([{"id": "sp1"}])],
                    "/spaces/sp1/content/files": [
                        _page([{"id": "f1", "name": "logo.png", "downloadURL": "https://files.example.com/f1"}])
                    ],
                }
            ),
        )
        assert result.raised is None
        assert result.rows == [{"id": "f1", "name": "logo.png", "space_id": "sp1"}]

    def test_resume_skips_completed_parents_and_resumes_current_at_token(self) -> None:
        result = _driver().run(
            "teams",
            route(
                {
                    "/orgs": [_page([{"id": "org1"}, {"id": "org2"}, {"id": "org3"}])],
                    "/orgs/org2/teams": [_page([{"id": "t2"}])],
                    "/orgs/org3/teams": [_page([{"id": "t3"}])],
                }
            ),
            resume_state=GitBookResumeConfig(
                fanout_state={
                    "completed": ["/orgs/org1/teams"],
                    "current": "/orgs/org2/teams",
                    "child_state": {"cursor": "tok2"},
                }
            ),
        )
        assert result.raised is None
        assert result.paths == ["/v1/orgs", "/v1/orgs/org2/teams", "/v1/orgs/org3/teams"]
        assert result.requests[1].param("page") == "tok2"
        assert result.rows == [
            {"id": "t2", "organization_id": "org2"},
            {"id": "t3", "organization_id": "org3"},
        ]


class TestFailLoud:
    @parameterized.expand([("bare_list", [{"id": "a"}]), ("missing_items", {"count": 1})])
    def test_unexpected_payload_fails_loud(self, _name: str, raw_body: Any) -> None:
        # A 200 body that isn't {"items": [...]} means the response shape changed — fail loud.
        result = _driver().run("organizations", [ScriptedResponse(json=raw_body)])
        assert isinstance(result.raised, ValueError)
        assert "matched nothing" in str(result.raised)

    @parameterized.expand([("unauthorized", 401), ("forbidden", 403), ("not_found", 404)])
    def test_client_errors_raise(self, _name: str, status: int) -> None:
        result = _driver().run("organizations", [ScriptedResponse(status=status, json={"items": []})])
        assert isinstance(result.raised, HTTPError)


class TestValidateCredentials:
    @parameterized.expand(
        [
            ("ok", 200, True, None),
        ]
    )
    def test_status_mapping(
        self,
        _name: str,
        status: int,
        expected_valid: bool,
        expected_message: str | None,
    ) -> None:
        with scripted_network(always(ScriptedResponse(status=status))) as network:
            assert validate_credentials("gb-token") == (expected_valid, expected_message)
        assert network.requests_log[0].path == "/v1/user"
        assert network.requests_log[0].headers["authorization"] == "Bearer gb-token"

    def test_connection_error_is_not_validated(self) -> None:
        with scripted_network(always(ConnectionError("boom"))) as network:
            assert validate_credentials("gb-token") == (False, "Could not validate GitBook API token")
        assert {request.path for request in network.requests_log} == {"/v1/user"}


class TestSourceResponse:
    @parameterized.expand(
        [
            ("organizations", ["id"]),
            ("spaces", ["id"]),
            ("collections", ["id"]),
            ("sites", ["organization_id", "id"]),
            ("members", ["organization_id", "id"]),
            ("teams", ["organization_id", "id"]),
            ("change_requests", ["space", "id"]),
            ("comments", ["space_id", "id"]),
        ]
    )
    def test_source_response_shape(self, endpoint: str, expected_primary_keys: list[str]) -> None:
        result = _driver().run(endpoint, [_page([])])
        assert result.raised is None
        assert result.response is not None
        assert result.response.name == endpoint
        assert result.response.primary_keys == expected_primary_keys
        # No stable creation timestamp exists on every object, so we don't partition by datetime.
        assert result.response.partition_mode is None

    def test_endpoint_catalog_is_consistent(self) -> None:
        assert set(GITBOOK_ENDPOINTS) == set(ENDPOINTS)
        # Fan-out endpoints whose ids are not documented as globally unique must carry the parent
        # id in their composite key, and that column must actually be injected into rows.
        for config in GITBOOK_ENDPOINTS.values():
            if config.parent_id_key is not None and config.parent_id_key in config.primary_keys:
                assert config.parent is not None
