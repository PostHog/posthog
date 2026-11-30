import base64
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from parameterized import parameterized

from products.warehouse_sources.sources.bamboohr._config import BambooHRSourceConfig
from products.warehouse_sources.sources.bamboohr.bamboohr import (
    BAMBOOHR_API_HOST,
    EMPLOYEE_BENEFIT_PLAN_REFUSED,
    EMPLOYEE_BENEFITS_FILTER_REJECTED,
    EMPLOYEE_TABLE_HISTORY_START,
    INVALID_SUBDOMAIN_MESSAGE,
    BambooHRResumeConfig,
    _base_url,
    _next_url,
    _page_from_url,
    validate_credentials,
)
from products.warehouse_sources.sources.bamboohr.settings import (
    BAMBOOHR_ENDPOINTS,
    CUSTOM_FIELD_ID,
    CUSTOM_FIELDS_PAGE_SIZE,
    CUSTOM_REPORTS_PAGE_SIZE,
    EMPLOYEE_TABLE_EMPLOYEE_ID,
    GOAL_ID,
    LOCATIONS_PAGE_SIZE,
)
from products.warehouse_sources.sources.bamboohr.source import BambooHRSource
from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    activate_safe_point,
    scripted_network,
    source_inputs,
)


def _driver(subdomain: str = "acme") -> SourceDriver:
    return SourceDriver(BambooHRSource(), BambooHRSourceConfig(subdomain=subdomain, api_key="key"))


class TestRows:
    @parameterized.expand(
        [
            (
                "employees_directory_envelope",
                "employees",
                {"fields": [{"id": "displayName"}], "employees": [{"id": "1"}, {"id": "2"}]},
                [{"id": "1"}, {"id": "2"}],
            ),
            (
                "top_level_list",
                "meta_fields",
                [{"id": "1", "name": "First Name"}],
                [{"id": "1", "name": "First Name"}],
            ),
            (
                "wrapped_list",
                "time_off_types",
                {"timeOffTypes": [{"id": "1"}]},
                [{"id": "1"}],
            ),
            (
                "dict_keyed_by_id",
                "meta_users",
                {"7": {"id": "7", "employeeId": "1"}, "8": {"id": "8", "employeeId": "2"}},
                [{"id": "7", "employeeId": "1"}, {"id": "8", "employeeId": "2"}],
            ),
            (
                "dict_with_single_entry",
                "meta_users",
                {"7": {"id": "7", "employeeId": "1"}},
                [{"id": "7", "employeeId": "1"}],
            ),
            ("empty_dict_yields_no_rows", "meta_users", {}, []),
            ("empty_wrapped_list_yields_no_rows", "time_off_types", {"timeOffTypes": []}, []),
            (
                "envelope_key_with_a_space",
                "benefit_coverages",
                {"Benefit Coverages": [{"id": "1", "shortName": "Employee Only"}]},
                [{"id": "1", "shortName": "Employee Only"}],
            ),
            (
                "training_type_without_category",
                "training_types",
                {"3": {"id": 3, "name": "Safety", "category": []}, "4": {"id": 4, "category": {"id": 1}}},
                [{"id": 3, "name": "Safety", "category": None}, {"id": 4, "category": {"id": 1}}],
            ),
            (
                "nested_deduction_sub_types_point_at_their_direct_parent",
                "benefit_deduction_types",
                [
                    {"id": 1, "deductionTypeName": "401(k)", "subTypes": []},
                    {
                        "id": "pretax",
                        "deductionTypeName": "Pre-Tax",
                        "subTypes": [
                            {"id": "medical", "subTypes": [{"id": 9}, {"id": 10}]},
                            {"id": 11},
                        ],
                    },
                ],
                [
                    {"id": "1", "deductionTypeName": "401(k)", "parentId": None},
                    {"id": "pretax", "deductionTypeName": "Pre-Tax", "parentId": None},
                    {"id": "medical", "parentId": "pretax"},
                    {"id": "9", "parentId": "medical"},
                    {"id": "10", "parentId": "medical"},
                    {"id": "11", "parentId": "pretax"},
                ],
            ),
            (
                "datasets_envelope",
                "datasets",
                {"datasets": [{"name": "employee", "label": "Employee"}]},
                [{"name": "employee", "label": "Employee"}],
            ),
            (
                "deduction_type_without_id_is_skipped",
                "benefit_deduction_types",
                [{"deductionTypeName": "No id", "subTypes": [{"id": 3}]}, {"id": 1}],
                [{"id": "1", "parentId": None}],
            ),
        ]
    )
    def test_rows_per_response_shape(
        self, _name: str, endpoint: str, payload: Any, expected: list[dict[str, Any]]
    ) -> None:
        result = _driver().run(endpoint, [ScriptedResponse(json=payload)])
        assert result.raised is None
        assert result.rows == expected

    def test_missing_data_key_fails_loudly(self) -> None:
        # A 200 body without the envelope key means the response shape changed — fail loud
        # rather than silently syncing zero rows.
        result = _driver().run("time_off_types", [ScriptedResponse(json={"somethingElse": []})])
        assert isinstance(result.raised, ValueError)
        assert "matched nothing" in str(result.raised)

    def test_non_list_body_for_bare_list_endpoint_fails_loudly(self) -> None:
        # meta/fields returns a bare JSON array; an object body is an unexpected shape change.
        result = _driver().run("meta_fields", [ScriptedResponse(json={"id": "1"})])
        assert isinstance(result.raised, ValueError)
        assert "list response body" in str(result.raised)

    def test_invalid_subdomain_rejected_before_any_request(self) -> None:
        result = _driver("acme/v1/employees/123?").run("employees", [])
        assert isinstance(result.raised, ValueError)
        assert result.requests == []

    def test_basic_auth_uses_api_key_as_username_and_redacts_it(self) -> None:
        result = _driver().run("employees", [ScriptedResponse(json={"employees": [{"id": "1"}]})])
        assert result.raised is None
        authorization = result.requests[0].headers["authorization"]
        assert base64.b64decode(authorization.removeprefix("Basic ")) == b"key:x"
        # The API key is the Basic auth *username* — it must be the redacted secret.
        assert any("key" in options.get("redact_values", ()) for options in result.session_options)


class TestPagination:
    def test_paginates_and_saves_state_after_each_yield(self) -> None:
        next_url = "https://api.bamboohr.com/api/gateway.php/acme/v1/p2"
        page1 = {"employees": [{"id": "1"}], "_links": {"next": next_url}}
        page2 = {"employees": [{"id": "2"}]}

        result = _driver().run("employees", [ScriptedResponse(json=page1), ScriptedResponse(json=page2)])

        assert result.raised is None
        assert [r["id"] for r in result.rows] == ["1", "2"]
        assert result.urls[1] == next_url
        # Checkpoint saved once (after page 1, pointing at page 2); the last page saves nothing.
        assert result.saved_states == [BambooHRResumeConfig(next_url=next_url)]

    def test_off_host_next_link_is_not_followed(self) -> None:
        page = {"employees": [{"id": "1"}], "_links": {"next": "http://169.254.169.254/latest/meta-data/"}}

        result = _driver().run("employees", [ScriptedResponse(json=page)])

        assert result.raised is None
        assert [r["id"] for r in result.rows] == ["1"]
        assert len(result.requests) == 1
        assert result.saved_states == []

    def test_resumes_from_saved_state(self) -> None:
        resume_url = "https://api.bamboohr.com/api/gateway.php/acme/v1/resume"
        result = _driver().run(
            "employees",
            [ScriptedResponse(json={"employees": [{"id": "9"}]})],
            resume_state=BambooHRResumeConfig(next_url=resume_url),
        )

        assert result.raised is None
        assert [r["id"] for r in result.rows] == ["9"]
        assert result.urls[0] == resume_url

    def test_tampered_resume_state_raises(self) -> None:
        result = _driver().run(
            "employees", [], resume_state=BambooHRResumeConfig(next_url="http://169.254.169.254/latest/meta-data/")
        )
        assert isinstance(result.raised, ValueError)
        assert "unexpected URL" in str(result.raised)
        assert result.requests == []


class TestNextUrl:
    @parameterized.expand(
        [
            (
                "underscore_links",
                {"_links": {"next": "https://api.bamboohr.com/api/gateway.php/acme/v1/p2"}},
                "https://api.bamboohr.com/api/gateway.php/acme/v1/p2",
            ),
            (
                "plain_links",
                {"links": {"next": "https://api.bamboohr.com/api/gateway.php/acme/v1/p2"}},
                "https://api.bamboohr.com/api/gateway.php/acme/v1/p2",
            ),
            ("no_links", {"data": []}, None),
            ("null_next", {"_links": {"next": None}}, None),
            ("empty_links_dict", {"_links": {}}, None),
            ("relative_next_ignored", {"_links": {"next": "/v1/employees?page=2"}}, None),
            ("off_host_ignored", {"_links": {"next": "http://169.254.169.254/latest/meta-data/"}}, None),
            ("list_payload", [{"id": "1"}], None),
        ]
    )
    def test_next_url(self, _name: str, payload: Any, expected: str | None) -> None:
        assert _next_url(payload) == expected


class TestValidateSubdomain:
    @parameterized.expand(
        [
            ("simple", "acme"),
            ("with_hyphen", "acme-corp"),
            ("with_digits", "acme123"),
        ]
    )
    def test_valid_subdomains_build_urls(self, _name: str, subdomain: str) -> None:
        assert _base_url(subdomain) == f"{BAMBOOHR_API_HOST}/{subdomain}"

    @parameterized.expand(
        [
            ("path_injection", "acme/v1/employees/123/tables/jobInfo?"),
            ("slash", "acme/admin"),
            ("query", "acme?foo=bar"),
            ("dot_segment", "../internal"),
            ("empty", ""),
            ("whitespace", "acme corp"),
            ("scheme", "http://169.254.169.254"),
        ]
    )
    def test_invalid_subdomains_rejected(self, _name: str, subdomain: str) -> None:
        # An editable, non-secret subdomain must never be able to inject path segments or query params.
        with pytest.raises(ValueError):
            _base_url(subdomain)


class TestValidateCredentials:
    @parameterized.expand(
        [
            ("ok", 200, None, True),
            ("unauthorized", 401, None, False),
            ("not_found_subdomain", 404, None, False),
            ("forbidden_at_source_create", 403, None, True),
            ("forbidden_for_schema", 403, "employees", False),
            ("unexpected", 400, None, False),
        ]
    )
    def test_validate_credentials_status_mapping(
        self, _name: str, status_code: int, schema_name: str | None, expected_valid: bool
    ) -> None:
        with scripted_network([ScriptedResponse(status=status_code)]) as network:
            valid, message = validate_credentials("acme", "key", schema_name)
        assert valid is expected_valid
        if not expected_valid:
            assert message is not None
        assert network.requests_log[0].path == "/api/gateway.php/acme/v1/meta/fields"

    def test_invalid_subdomain_rejected_before_request(self) -> None:
        with scripted_network([]) as network:
            valid, message = validate_credentials("acme/v1/employees/123?", "key")
        assert valid is False
        assert message == INVALID_SUBDOMAIN_MESSAGE
        assert network.requests_log == []


class TestEmployeeTableStreams:
    def test_flattens_the_employee_map_onto_rows(self) -> None:
        payload = {
            "table": "jobInfo",
            "employees": {
                "2": {
                    "lastChanged": "2024-03-01T00:00:00+00:00",
                    # The row carries a stale employeeId; the map key is what the API grouped by.
                    "rows": [{"id": "20", "employeeId": "999", "jobTitle": "Engineer"}],
                },
                "1": {
                    "lastChanged": "2024-01-01T00:00:00+00:00",
                    "rows": [{"id": "10", "jobTitle": "Designer"}, {"id": "11", "jobTitle": "Lead"}],
                },
            },
        }

        result = _driver().run("employee_job_info", [ScriptedResponse(json=payload)])

        assert result.raised is None
        assert result.paths[0] == "/api/gateway.php/acme/v1/employees/changed/tables/jobInfo"
        # Employees come back in map order, so the rows must be re-sorted onto the cursor before
        # the pipeline checkpoints a watermark against them.
        assert result.rows == [
            {"id": "10", "jobTitle": "Designer", "employeeId": "1", "lastChanged": "2024-01-01T00:00:00+00:00"},
            {"id": "11", "jobTitle": "Lead", "employeeId": "1", "lastChanged": "2024-01-01T00:00:00+00:00"},
            {"id": "20", "employeeId": "2", "jobTitle": "Engineer", "lastChanged": "2024-03-01T00:00:00+00:00"},
        ]

    @parameterized.expand(
        [
            ("missing_employees_key", {"table": "jobInfo"}),
            ("employees_is_a_list", {"employees": [{"id": "1"}]}),
        ]
    )
    def test_unexpected_shape_fails_loudly(self, _name: str, payload: Any) -> None:
        result = _driver().run("employee_job_info", [ScriptedResponse(json=payload)])
        assert isinstance(result.raised, ValueError)
        assert "'employees' object" in str(result.raised)

    @parameterized.expand(
        [
            ("watermark_as_string", "2024-05-06T07:08:09+00:00", "2024-05-06T07:08:09+00:00"),
            ("watermark_as_datetime", datetime(2024, 5, 6, 7, 8, 9, tzinfo=UTC), "2024-05-06T07:08:09+00:00"),
            ("no_watermark_yet", None, EMPLOYEE_TABLE_HISTORY_START.isoformat()),
        ]
    )
    def test_incremental_sync_sends_the_watermark(self, _name: str, watermark: Any, expected: str) -> None:
        result = _driver().run(
            "employee_job_info",
            [ScriptedResponse(json={"employees": {}})],
            incremental_field="lastChanged",
            db_incremental_field_last_value=watermark,
        )

        assert result.raised is None
        assert result.requests[0].param("since") == expected
        assert result.queries[0] == {"since": (expected,)}


class TestTimesheetEntries:
    def test_entries_from_every_window_are_yielded(self) -> None:
        window = BAMBOOHR_ENDPOINTS["timesheet_entries"].chunked_date_window
        assert window is not None
        request_count = -(-(window.history_days + 1) // window.chunk_days)
        responses = [ScriptedResponse(json=[]) for _ in range(request_count)]
        responses[0] = ScriptedResponse(json=[{"id": 1}])
        responses[-1] = ScriptedResponse(json=[{"id": 2}])

        result = _driver().run("timesheet_entries", responses)

        assert result.raised is None
        assert result.rows == [{"id": 1}, {"id": 2}]

    def test_non_list_body_fails_loudly(self) -> None:
        result = _driver().run("timesheet_entries", [ScriptedResponse(json={"error": "nope"})])
        assert isinstance(result.raised, ValueError)
        assert "list response body" in str(result.raised)


class TestEmployeeFanout:
    @parameterized.expand(
        [
            (
                "time_off_policies",
                "employee_time_off_policies",
                [{"timeOffPolicyId": "5", "timeOffTypeId": 1}],
                {"timeOffPolicyId": "5", "timeOffTypeId": 1, "employeeId": "7"},
            ),
            (
                "time_off_balances",
                "employee_time_off_balances",
                [{"timeOffType": "1", "balance": "24.50"}],
                {"timeOffType": "1", "balance": "24.50", "employeeId": "7"},
            ),
            (
                "goals",
                "employee_goals",
                {"goals": [{"id": "4", "title": "Ship the thing"}]},
                {"id": "4", "title": "Ship the thing", "employeeId": "7"},
            ),
            (
                "trainings_keyed_by_record_id",
                "employee_trainings",
                {"12": {"id": 12, "employeeId": "7", "type": "3", "completed": "2026-01-05"}},
                {"id": 12, "employeeId": "7", "type": "3", "completed": "2026-01-05"},
            ),
        ]
    )
    def test_child_rows_carry_the_parent_employee_id(
        self, _name: str, endpoint: str, payload: Any, expected: dict[str, Any]
    ) -> None:
        result = _driver().run(
            endpoint,
            [ScriptedResponse(json={"employees": [{"id": "7"}]}), ScriptedResponse(json=payload)],
        )

        assert result.raised is None
        assert result.rows == [expected]
        assert result.paths[0] == "/api/gateway.php/acme/v1/employees/directory"

    def test_training_not_found_fails_the_sync(self) -> None:
        # BambooHR documents this 404 as a bad request url, so ignoring it would hide a wrong path
        # behind a table that syncs with no rows.
        result = _driver().run(
            "employee_trainings",
            [ScriptedResponse(json={"employees": [{"id": "7"}]}), ScriptedResponse(status=404, json={})],
        )

        assert result.raised is not None
        assert result.rows == []


class TestStaticEndpointParams:
    @parameterized.expand(
        [
            # Each of these defaults to a narrowed slice of the collection, so the param is what
            # keeps the synced table complete rather than a silently filtered subset.
            ("job_openings", [], {"statusGroups": "ALL"}),
            ("applicant_statuses", [], {}),
            ("ats_locations", [], {}),
        ]
    )
    def test_list_endpoint_request(self, endpoint: str, payload: Any, expected: dict[str, Any]) -> None:
        result = _driver().run(endpoint, [ScriptedResponse(json=payload)])
        assert result.raised is None
        assert result.queries[0] == {name: (str(value),) for name, value in expected.items()}


class TestApplicationsPagination:
    @parameterized.expand(
        [
            ("pagination_complete", {"applications": [{"id": 1}], "paginationComplete": True}),
            ("no_next_page_url", {"applications": [{"id": 1}], "paginationComplete": False, "nextPageUrl": None}),
            ("empty_page", {"applications": [], "paginationComplete": False, "nextPageUrl": "?page=2"}),
        ]
    )
    def test_walk_terminates(self, _name: str, payload: Any) -> None:
        result = _driver().run("applications", [ScriptedResponse(json=payload)])
        assert result.raised is None
        assert len(result.requests) == 1

    def test_unreadable_next_link_still_advances(self) -> None:
        # A next link we cannot parse a page out of must not silently truncate the table.
        page1 = {"applications": [{"id": 1}], "paginationComplete": False, "nextPageUrl": "/next"}
        page2 = {"applications": [{"id": 2}], "paginationComplete": True}

        result = _driver().run("applications", [ScriptedResponse(json=page1), ScriptedResponse(json=page2)])

        assert result.raised is None
        assert [r["id"] for r in result.rows] == [1, 2]
        assert result.requests[1].param("page") == "1"

    @parameterized.expand(
        [
            ("absolute", "https://acme.bamboohr.com/api/v1/x?page=3&limit=50", 3),
            ("relative", "/api/v1/x?page=0", 0),
            ("no_page_param", "https://acme.bamboohr.com/api/v1/x?limit=50", None),
            ("non_numeric", "https://acme.bamboohr.com/api/v1/x?page=abc", None),
            ("not_a_string", None, None),
        ]
    )
    def test_page_from_url(self, _name: str, url: Any, expected: int | None) -> None:
        assert _page_from_url(url) == expected


class TestPageLinksPagination:
    @parameterized.expand(
        [
            ("timesheets", "v1/time-tracking/timesheets", {"sort": "startDate asc", "pageSize": 200}, {}),
            ("hour_entries", "v1/time-tracking/hour-entries", {"sort": "date asc", "pageSize": 200}, {}),
            ("clock_entries", "v1/time-tracking/clock-entries", {"sort": "start asc", "pageSize": 200}, {}),
            ("holidays", "v1/holidays", {"orderBy": "startDate asc", "pageSize": 100}, {"next": None}),
            ("custom_fields", "v1/hris/custom-fields", {"pageSize": 1000}, {"next": None}),
            ("archived_custom_fields", "v1/hris/custom-fields/archived", {"pageSize": 1000}, {}),
            (
                "time_tracking_employees",
                "v1/time-tracking/employees",
                {"orderBy": "employeeId asc", "pageSize": 100},
                {},
            ),
            (
                "time_tracking_configurations",
                "v1/time-tracking/configurations",
                {"orderBy": "createdAt asc", "pageSize": 100},
                {},
            ),
            ("time_tracking_kiosks", "v1/time-tracking/kiosks", {"orderBy": "createdAt asc", "pageSize": 100}, {}),
            (
                "time_tracking_time_clocks",
                "v1/time-tracking/time-clocks",
                {"orderBy": "serialNumber asc", "pageSize": 100},
                {},
            ),
        ]
    )
    def test_walks_pages_by_the_next_link(
        self, endpoint: str, path: str, params: dict[str, Any], last_links: dict[str, Any]
    ) -> None:
        page1 = {
            "data": [{"id": 1}],
            "meta": {"page": 1, "pageSize": 1, "totalPages": 2, "totalItems": 2},
            "_links": {"next": {"href": f"https://acme.bamboohr.com/api/{path}?page=2&pageSize=1"}},
        }
        page2 = {
            "data": [{"id": 2}],
            "meta": {"page": 2, "pageSize": 1, "totalPages": 2, "totalItems": 2},
            "_links": last_links,
        }

        result = _driver().run(endpoint, [ScriptedResponse(json=page1), ScriptedResponse(json=page2)])

        assert result.raised is None
        assert [r["id"] for r in result.rows] == [1, 2]
        # The next link points at the company domain, so the walk stays on the gateway and only
        # reuses the link's page number.
        assert result.paths == [f"/api/gateway.php/acme/{path}"] * 2
        assert result.queries[0] == {name: (str(value),) for name, value in params.items()}
        assert result.queries[1] == {name: (str(value),) for name, value in {**params, "page": 2}.items()}


_REPORTS_URL = "https://acme.bamboohr.com/api/v1/custom-reports"


class TestCustomReportsPagination:
    @parameterized.expand(
        [
            (
                "documented_envelope_stops_on_total_pages",
                [
                    {"current_page": 1, "total_pages": 2, "next_page": f"{_REPORTS_URL}?page=2&page_size=1"},
                    {"current_page": 2, "total_pages": 2, "next_page": None},
                ],
                [None, "2"],
            ),
            (
                "next_page_on_the_last_page_is_ignored",
                [
                    {"current_page": 1, "total_pages": 2, "next_page": f"{_REPORTS_URL}?page=2&page_size=1"},
                    {"current_page": 2, "total_pages": 2, "next_page": f"{_REPORTS_URL}?page=3&page_size=1"},
                ],
                [None, "2"],
            ),
            (
                "clamped_page_ends_the_walk",
                [
                    {"current_page": 1, "next_page": f"{_REPORTS_URL}?page=3&page_size=1"},
                    {"current_page": 2, "next_page": f"{_REPORTS_URL}?page=3&page_size=1"},
                ],
                [None, "3"],
            ),
            ("null_next_page", [{"next_page": None}], [None]),
            ("first_next_page_names_page_one", [{"next_page": f"{_REPORTS_URL}?page=1&page_size=1"}], [None]),
            ("next_page_without_a_page_number", [{"next_page": f"{_REPORTS_URL}?cursor=abc"}], [None]),
            (
                "next_page_names_the_same_page",
                [
                    {"next_page": f"{_REPORTS_URL}?page=2&page_size=1"},
                    {"next_page": f"{_REPORTS_URL}?page=2&page_size=1"},
                ],
                [None, "2"],
            ),
        ]
    )
    def test_walk_never_asks_past_the_last_page(
        self, _name: str, paginations: list[dict[str, Any]], expected_pages: list[str | None]
    ) -> None:
        # An out-of-range page is clamped to the last page, so a request past it repeats rows.
        responses = [
            ScriptedResponse(json={"reports": [{"id": i, "name": f"Report {i}"}], "pagination": pagination})
            for i, pagination in enumerate(paginations, start=1)
        ]

        result = _driver().run("custom_reports", responses)

        assert result.raised is None
        assert [r["id"] for r in result.rows] == list(range(1, len(expected_pages) + 1))
        assert result.paths == ["/api/gateway.php/acme/v1/custom-reports"] * len(expected_pages)
        assert result.queries == [
            {"page_size": (str(CUSTOM_REPORTS_PAGE_SIZE),), **({"page": (page,)} if page else {})}
            for page in expected_pages
        ]


class TestEmployeeBenefits:
    def test_enrollments_of_every_plan_carry_the_employee(self) -> None:
        responses = [
            ScriptedResponse(json={"companyBenefits": [{"id": "10"}, {"id": "not-a-number"}, {"id": "11"}]}),
            ScriptedResponse(
                json={
                    "employeeBenefits": [
                        {
                            "employeeId": 7,
                            "payFrequency": "biweekly",
                            "employeeBenefit": [
                                {"companyBenefitId": "10", "enrollmentStatusEffectiveDate": "2026-01-01"},
                                {"companyBenefitId": "10", "enrollmentStatusEffectiveDate": "2027-01-01"},
                            ],
                        },
                        {"employeeId": 8, "payFrequency": None, "employeeBenefit": []},
                    ]
                }
            ),
            ScriptedResponse(json={"employeeBenefits": []}),
        ]

        result = _driver().run("employee_benefits", responses)

        assert result.raised is None
        assert result.rows == [
            {
                "companyBenefitId": "10",
                "enrollmentStatusEffectiveDate": "2026-01-01",
                EMPLOYEE_TABLE_EMPLOYEE_ID: "7",
                "payFrequency": "biweekly",
            },
            {
                "companyBenefitId": "10",
                "enrollmentStatusEffectiveDate": "2027-01-01",
                EMPLOYEE_TABLE_EMPLOYEE_ID: "7",
                "payFrequency": "biweekly",
            },
        ]
        # The endpoint refuses a request without a filter, and it reads the filter from the body.
        assert [(r.method, r.path, r.json()) for r in result.requests[1:]] == [
            ("GET", "/api/gateway.php/acme/v1/benefit/employee_benefit", {"filters": {"companyBenefitId": 10}}),
            ("GET", "/api/gateway.php/acme/v1/benefit/employee_benefit", {"filters": {"companyBenefitId": 11}}),
        ]

    @parameterized.expand(
        [
            ("only_plan_refused", [400], EMPLOYEE_BENEFITS_FILTER_REJECTED),
            ("every_plan_refused", [400, 400, 400], EMPLOYEE_BENEFITS_FILTER_REJECTED),
            ("plan_refused_after_one_got_through", [200, 400, 200], f"{EMPLOYEE_BENEFIT_PLAN_REFUSED} 2:"),
            ("first_plan_refused_before_one_got_through", [400, 200, 200], f"{EMPLOYEE_BENEFIT_PLAN_REFUSED} 1:"),
        ]
    )
    def test_refused_plans_fail_the_sync(self, _name: str, statuses: list[int], expected_error: str) -> None:
        # Only a 400 on every plan means the filter body was dropped. A 400 on some plans must still
        # fail the sync, because a full refresh without those plans deletes their enrollments.
        def respond(request: RecordedRequest) -> ScriptedResponse:
            if request.path.endswith("/v1/benefit/company_benefit"):
                return ScriptedResponse(json={"companyBenefits": [{"id": str(i)} for i in range(1, len(statuses) + 1)]})
            plan_id = request.json()["filters"]["companyBenefitId"]
            if statuses[plan_id - 1] == 400:
                return ScriptedResponse(status=400, json={"message": "invalid companyBenefitId"})
            return ScriptedResponse(
                json={"employeeBenefits": [{"employeeId": 7, "employeeBenefit": [{"companyBenefitId": str(plan_id)}]}]}
            )

        result = _driver().run("employee_benefits", respond)

        assert isinstance(result.raised, ValueError)
        assert expected_error in str(result.raised)

    def test_plans_without_enrollments_reach_a_safe_point(self) -> None:
        def respond(request: RecordedRequest) -> ScriptedResponse:
            if request.path.endswith("/v1/benefit/company_benefit"):
                return ScriptedResponse(json={"companyBenefits": [{"id": str(i)} for i in range(6)]})
            return ScriptedResponse(json={"employeeBenefits": []})

        source = BambooHRSource()
        inputs = source_inputs("employee_benefits")
        manager = source.get_resumable_source_manager(inputs)
        config = BambooHRSourceConfig(subdomain="acme", api_key="key")
        with (
            scripted_network(respond) as network,
            activate_safe_point(network.note_progress, covers_framework_checkpoints=False),
        ):
            items = source.source_for_pipeline(config, manager, inputs).items()
            assert isinstance(items, Iterator)
            assert list(items) == []
            assert len(network.requests_log) == 7
            assert network.longest_run_without_progress <= 3


class TestLocationsPagination:
    def test_walks_every_page_of_active_and_archived_locations(self) -> None:
        pages = [
            ScriptedResponse(json={"data": [{"id": "1"}]}),
            ScriptedResponse(json={"data": [{"id": "2"}]}),
            ScriptedResponse(json={"data": []}),
            ScriptedResponse(json={"data": [{"id": "3"}]}),
            ScriptedResponse(json={"data": []}),
        ]

        result = _driver().run("locations", pages)

        # The endpoint answers with active locations only, so an archived location a synced
        # employee still points at reaches the table through the second walk.
        assert result.raised is None
        assert [r["id"] for r in result.rows] == ["1", "2", "3"]
        assert result.paths[0] == "/api/gateway.php/acme/v1/hris/org/locations"
        assert result.params("filter") == [
            "archived eq false",
            "archived eq false",
            "archived eq false",
            "archived eq true",
            "archived eq true",
        ]
        # Each walk pages from zero and stops on its first empty page.
        assert result.params("page") == ["0", "1", "2", "0", "1"]
        assert set(result.params("pageSize")) == {str(LOCATIONS_PAGE_SIZE)}

    def test_missing_data_key_fails_loudly(self) -> None:
        result = _driver().run("locations", [ScriptedResponse(json={"meta": {}})])
        assert isinstance(result.raised, ValueError)
        assert "matched nothing" in str(result.raised)


class TestGoalStreams:
    def test_comments_walk_every_goal_of_every_employee(self) -> None:
        responses = [
            ScriptedResponse(json={"employees": [{"id": "7"}, {"id": "8"}]}),
            ScriptedResponse(json={"goals": [{"id": "4"}, {"id": "5"}]}),
            ScriptedResponse(json={"comments": [{"id": "100", "text": "nice"}]}),
            ScriptedResponse(json={"comments": []}),
            ScriptedResponse(json={"goals": []}),
        ]

        result = _driver().run("employee_goal_comments", responses)

        # A comment row names neither its goal nor its employee, so both have to be stamped on.
        assert result.raised is None
        assert result.rows == [{"id": "100", "text": "nice", "employeeId": "7", GOAL_ID: "4"}]
        assert result.paths == [
            "/api/gateway.php/acme/v1/employees/directory",
            "/api/gateway.php/acme/v1/performance/employees/7/goals",
            "/api/gateway.php/acme/v1/performance/employees/7/goals/4/comments",
            "/api/gateway.php/acme/v1/performance/employees/7/goals/5/comments",
            "/api/gateway.php/acme/v1/performance/employees/8/goals",
        ]

    def test_ids_from_the_api_cannot_extend_the_request_path(self) -> None:
        responses = [
            ScriptedResponse(json={"employees": [{"id": "7/../../meta/users?"}]}),
            ScriptedResponse(json={"goals": []}),
        ]

        result = _driver().run("employee_goal_comments", responses)

        assert result.raised is None
        assert result.paths[1] == ("/api/gateway.php/acme/v1/performance/employees/7%2F..%2F..%2Fmeta%2Fusers%3F/goals")


class TestCustomFieldListValues:
    def test_values_carry_their_field_and_non_list_fields_are_skipped(self) -> None:
        responses = [
            ScriptedResponse(json={"data": [{"id": "4001"}, {"id": "4002"}], "_links": {}}),
            ScriptedResponse(
                json={"id": "4001", "type": "list", "values": [{"id": "1", "display": "Red", "count": 3}]}
            ),
            ScriptedResponse(status=422, json={"title": "Invalid custom field ID."}),
        ]

        result = _driver().run("custom_field_list_values", responses)

        # Value ids repeat across fields, so the field id has to be on every row.
        assert result.raised is None
        assert result.rows == [{"id": "1", "display": "Red", "count": 3, CUSTOM_FIELD_ID: "4001"}]
        assert result.paths == [
            "/api/gateway.php/acme/v1/hris/custom-fields",
            "/api/gateway.php/acme/v1/hris/custom-fields/4001/list-values",
            "/api/gateway.php/acme/v1/hris/custom-fields/4002/list-values",
        ]
        assert result.queries[0] == {"pageSize": (str(CUSTOM_FIELDS_PAGE_SIZE),)}

    def test_field_ids_from_the_api_cannot_extend_the_request_path(self) -> None:
        responses = [
            ScriptedResponse(json={"data": [{"id": "../../other?x="}], "_links": {}}),
            ScriptedResponse(json={"id": "x", "values": [{"id": "1"}]}),
        ]

        result = _driver().run("custom_field_list_values", responses)

        assert result.raised is None
        assert result.paths[1] == "/api/gateway.php/acme/v1/hris/custom-fields/..%2F..%2Fother%3Fx%3D/list-values"
        assert result.rows == [{"id": "1", CUSTOM_FIELD_ID: "../../other?x="}]


class TestEndpointCatalog:
    @parameterized.expand(
        [
            (name,)
            for name, config in BAMBOOHR_ENDPOINTS.items()
            if config.employee_table
            or config.custom_iterator == "goal_comments"
            or (config.fanout is not None and config.fanout.parent_name == "employees")
        ]
    )
    def test_employee_scoped_endpoints_key_on_the_employee(self, endpoint: str) -> None:
        # These ids are only unique within one employee, so a key without the employee collides
        # across the directory and every later merge multi-matches the duplicates.
        assert EMPLOYEE_TABLE_EMPLOYEE_ID in BAMBOOHR_ENDPOINTS[endpoint].primary_keys


class TestBambooHRSource:
    @parameterized.expand([(endpoint,) for endpoint in BAMBOOHR_ENDPOINTS])
    def test_source_response_shape(self, endpoint: str) -> None:
        result = _driver().run(endpoint, [])
        assert result.response is not None
        assert result.response.name == endpoint
        assert result.response.primary_keys == BAMBOOHR_ENDPOINTS[endpoint].primary_keys
