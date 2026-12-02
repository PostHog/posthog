from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import parse_qsl, urlsplit

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.sdk.testing import (
    RecordedRequest,
    ScriptedResponse,
    SourceDriver,
    UnexpectedRequest,
    always,
    scripted_network,
)
from products.warehouse_sources.sources.tally._config import TallySourceConfig
from products.warehouse_sources.sources.tally.settings import (
    FORMS_PAGE_SIZE,
    SUBMISSION_FILTER_ALL,
    SUBMISSION_FILTER_COMPLETED,
    SUBMISSIONS_PAGE_SIZE,
    TALLY_API_VERSION_2025_02_01,
    TALLY_API_VERSION_2026_08_04,
    TALLY_BASE_URL,
    TALLY_VERSION_HEADER,
    WEBHOOKS_PAGE_SIZE,
)
from products.warehouse_sources.sources.tally.source import TallySource
from products.warehouse_sources.sources.tally.tally import TallyResumeConfig

BASE = TALLY_BASE_URL

# The `tally-version` values the API accepted when last checked. Its 400 for any other value lists
# them, and the changelog can name dates that are not accepted yet.
TALLY_ACCEPTED_VERSIONS = {
    "2025-01-15",
    "2025-02-01",
    "2025-05-30",
    "2026-02-09",
    "2026-05-07",
    "2026-06-02",
    "2026-06-19",
    "2026-06-23",
    "2026-08-04",
}
FORMS_PAGE_1 = f"{BASE}/forms?limit={FORMS_PAGE_SIZE}&page=1"


def _resp(body: Any, status: int = 200) -> ScriptedResponse:
    return ScriptedResponse(status=status, json=body)


def _page(rows: list[dict[str, Any]], key: str = "items", has_more: bool = False) -> ScriptedResponse:
    return _resp({key: rows, "page": 1, "limit": 50, "hasMore": has_more})


def _norm(url: str) -> tuple[str, tuple[tuple[str, str], ...]]:
    parts = urlsplit(url)
    return parts.path, tuple(sorted(parse_qsl(parts.query)))


def _driver(submission_filter: Literal["completed", "all"] = SUBMISSION_FILTER_COMPLETED) -> SourceDriver:
    return SourceDriver(TallySource(), TallySourceConfig(api_key="key", submission_filter=submission_filter))


def _by_url(responses_by_url: dict[str, list[ScriptedResponse]]) -> Callable[[RecordedRequest], ScriptedResponse]:
    normalized = {_norm(url): list(queue) for url, queue in responses_by_url.items()}

    def respond(request: RecordedRequest) -> ScriptedResponse:
        queue = normalized.get(_norm(request.url))
        if not queue:
            raise UnexpectedRequest(f"unexpected request url {request.url!r}")
        return queue.pop(0)

    return respond


class TestSourceResponseShape:
    @parameterized.expand(
        [
            ("workspaces", ["id"], "createdAt", "asc"),
            ("forms", ["id"], "createdAt", "asc"),
            ("questions", ["formId", "id"], "createdAt", "asc"),
            ("submissions", ["formId", "id"], "submittedAt", "desc"),
            ("webhooks", ["id"], "createdAt", "asc"),
            ("folders", ["workspaceId", "id"], "createdAt", "asc"),
        ]
    )
    def test_shape(
        self,
        endpoint: str,
        expected_keys: list[str],
        expected_partition_key: str,
        expected_sort_mode: str,
    ) -> None:
        empty: dict[str, list[Any]] = {key: [] for key in ("items", "webhooks", "submissions", "questions", "folders")}
        response = _driver().run(endpoint, always(_resp({**empty, "hasMore": False}))).response
        assert response is not None
        assert response.name == endpoint
        # Child tables aggregate rows from every form, so their key must carry the parent form id.
        assert response.primary_keys == expected_keys
        assert response.partition_keys == [expected_partition_key]
        assert response.partition_mode == "datetime"
        # Submissions interleave one form's history after another's, so the stream is not globally
        # ascending and the watermark must only advance once the whole sync finishes.
        assert response.sort_mode == expected_sort_mode


class TestPagination:
    def test_follows_has_more_across_pages(self) -> None:
        responses = {
            FORMS_PAGE_1: [_page([{"id": "F1"}], has_more=True)],
            f"{BASE}/forms?limit={FORMS_PAGE_SIZE}&page=2": [_page([{"id": "F2"}], has_more=False)],
        }
        result = _driver().run("forms", _by_url(responses))
        assert result.rows == [{"id": "F1"}, {"id": "F2"}]
        assert result.params("page") == ["1", "2"]

    @parameterized.expand(
        [
            ("workspaces", f"{BASE}/workspaces?page=1", "items", None),
            ("forms", FORMS_PAGE_1, "items", FORMS_PAGE_SIZE),
            ("webhooks", f"{BASE}/webhooks?limit={WEBHOOKS_PAGE_SIZE}&page=1", "webhooks", WEBHOOKS_PAGE_SIZE),
        ]
    )
    def test_top_level_endpoint_request_shape(
        self, endpoint: str, url: str, selector: str, expected_limit: int | None
    ) -> None:
        # /workspaces documents no page-size param, so sending one would be an undocumented param;
        # the other two carry the vendor's documented maximum.
        result = _driver().run(endpoint, _by_url({url: [_page([{"id": "X"}], key=selector)]}))
        assert result.rows == [{"id": "X"}]
        assert result.requests[0].param("limit") == (str(expected_limit) if expected_limit is not None else None)


class TestTopLevelResume:
    def test_resumes_from_saved_page(self) -> None:
        responses = {f"{BASE}/forms?limit={FORMS_PAGE_SIZE}&page=4": [_page([{"id": "F9"}])]}
        result = _driver().run("forms", _by_url(responses), resume_state=TallyResumeConfig(next_page=4))
        assert result.rows == [{"id": "F9"}]
        assert result.params("page") == ["4"]


class TestFanOut:
    @parameterized.expand([(SUBMISSION_FILTER_COMPLETED,), (SUBMISSION_FILTER_ALL,)])
    def test_submission_filter_is_sent_verbatim(self, submission_filter: Literal["completed", "all"]) -> None:
        # Tally documents no default for `filter`, so the chosen value must always be sent.
        responses = {
            FORMS_PAGE_1: [_page([{"id": "F1"}])],
            f"{BASE}/forms/F1/submissions?limit={SUBMISSIONS_PAGE_SIZE}&page=1&filter={submission_filter}": [
                _resp({"submissions": [], "hasMore": False})
            ],
        }
        result = _driver(submission_filter).run("submissions", _by_url(responses))
        assert result.requests[1].param("filter") == submission_filter

    @parameterized.expand(
        [
            ("unpinned", None, TALLY_API_VERSION_2026_08_04),
            ("pinned_2025_02_01", TALLY_API_VERSION_2025_02_01, TALLY_API_VERSION_2025_02_01),
            ("pinned_2026_08_04", TALLY_API_VERSION_2026_08_04, TALLY_API_VERSION_2026_08_04),
        ]
    )
    def test_every_request_sends_the_pinned_version(
        self, _name: str, api_version: str | None, expected_header: str
    ) -> None:
        responses = {
            FORMS_PAGE_1: [_page([{"id": "F1"}])],
            f"{BASE}/forms/F1/submissions?limit={SUBMISSIONS_PAGE_SIZE}&page=1&filter={SUBMISSION_FILTER_COMPLETED}": [
                _resp({"submissions": [], "hasMore": False})
            ],
        }
        result = _driver().run("submissions", _by_url(responses), api_version=api_version)
        assert [request.headers.get(TALLY_VERSION_HEADER) for request in result.requests] == [expected_header] * 2

    def test_resume_continues_mid_form_from_the_saved_page(self) -> None:
        responses = {
            FORMS_PAGE_1: [_page([{"id": "F1"}])],
            f"{BASE}/forms/F1/submissions?limit={SUBMISSIONS_PAGE_SIZE}&page=3&filter=completed": [
                _resp({"submissions": [{"id": "S3"}], "hasMore": False})
            ],
        }
        state = TallyResumeConfig(
            fanout_state={"completed": [], "current": "/forms/F1/submissions", "child_state": {"page": 3}}
        )
        result = _driver().run("submissions", _by_url(responses), resume_state=state)
        assert result.rows == [{"id": "S3", "formId": "F1"}]
        assert result.requests[1].param("page") == "3"


def _analytics_responses(path: str, body: ScriptedResponse) -> dict[str, list[ScriptedResponse]]:
    # Every analytics endpoint requires `period`; without it Tally rejects the request.
    return {
        FORMS_PAGE_1: [_page([{"id": "F1"}])],
        f"{BASE}/forms/F1/analytics/{path}?period=all": [body],
    }


class TestFormAnalytics:
    @parameterized.expand(
        [
            (
                "time_series_one_row_per_bucket",
                "form_analytics_visits",
                "visits",
                _resp({"data": {"2026-01": {"totalVisits": 4}, "2026-02": {"totalVisits": 0}}, "interval": 30}),
                [
                    {"formId": "F1", "bucket": "2026-01", "interval": 30, "totalVisits": 4},
                    {"formId": "F1", "bucket": "2026-02", "interval": 30, "totalVisits": 0},
                ],
            ),
            (
                "time_series_null_data_yields_nothing",
                "form_analytics_submissions",
                "submissions",
                _resp({"data": None, "interval": 30}),
                [],
            ),
            (
                "dimensions_one_row_per_value_and_null_or_scalar_keys_skipped",
                "form_analytics_dimensions",
                "dimensions",
                _resp({"browser": {"Chrome": 5, "Firefox": 2}, "country": {"BE": 7}, "language": None, "total": 14}),
                [
                    {"formId": "F1", "dimension": "browser", "value": "Chrome", "visits": 5},
                    {"formId": "F1", "dimension": "browser", "value": "Firefox", "visits": 2},
                    {"formId": "F1", "dimension": "country", "value": "BE", "visits": 7},
                ],
            ),
            (
                "drop_off_question_rows_keep_the_data_window",
                "form_analytics_drop_off",
                "drop-off",
                _resp(
                    {
                        "stats": {"totalVisitors": 9},
                        "dataAvailableSince": "2026-03-01T00:00:00.000Z",
                        "shouldShowDataCutoffNotice": True,
                        "data": [{"blockGroupUuid": "b-1", "views": 9, "drops": 2}],
                        "hasConditionalLogic": False,
                    }
                ),
                [
                    {
                        "blockGroupUuid": "b-1",
                        "views": 9,
                        "drops": 2,
                        "formId": "F1",
                        "dataAvailableSince": "2026-03-01T00:00:00.000Z",
                        "hasConditionalLogic": False,
                    }
                ],
            ),
            (
                "drop_off_null_data_yields_nothing",
                "form_analytics_drop_off",
                "drop-off",
                _resp({"data": None, "dataAvailableSince": None}),
                [],
            ),
        ]
    )
    def test_rows_per_form(
        self, _name: str, endpoint: str, path: str, body: ScriptedResponse, expected: list[dict[str, Any]]
    ) -> None:
        result = _driver().run(endpoint, _by_url(_analytics_responses(path, body)))
        assert result.raised is None
        assert result.rows == expected

    @parameterized.expand(
        [
            ("time_series_without_data", "form_analytics_visits", "visits", {"buckets": [], "interval": 30}),
            (
                "dimension_breakdown_as_list",
                "form_analytics_dimensions",
                "dimensions",
                {"browser": [{"value": "Chrome", "visits": 5}]},
            ),
            ("dimensions_without_known_breakdown", "form_analytics_dimensions", "dimensions", {"message": "error"}),
            (
                "dimensions_wrapped_in_data",
                "form_analytics_dimensions",
                "dimensions",
                {"data": {"browser": {"Chrome": 5}}},
            ),
            ("drop_off_without_data", "form_analytics_drop_off", "drop-off", {"questions": []}),
        ]
    )
    def test_unexpected_shape_fails_loud(self, _name: str, endpoint: str, path: str, body: dict[str, Any]) -> None:
        # A changed body shape must fail the sync, not replace the table with zero rows.
        result = _driver().run(endpoint, _by_url(_analytics_responses(path, _resp(body))))
        assert isinstance(result.raised, ValueError)
        assert endpoint in str(result.raised)
        assert result.rows == []


class TestWebhookSecrets:
    def test_signing_secret_and_headers_are_nulled_and_kept_out_of_capture(self) -> None:
        # Webhook signing secrets and custom auth headers are credentials — persisting them would let
        # anyone with warehouse read access forge signed deliveries or reuse embedded tokens. They
        # must land as null, and the raw responses must stay out of HTTP sample capture.
        responses = {
            f"{BASE}/webhooks?limit={WEBHOOKS_PAGE_SIZE}&page=1": [
                _page(
                    [
                        {
                            "id": "W1",
                            "url": "https://example.com/hook",
                            "signingSecret": "shh",
                            "httpHeaders": [{"name": "X-Auth", "value": "tok"}],
                        }
                    ],
                    key="webhooks",
                )
            ],
        }
        result = _driver().run("webhooks", _by_url(responses))

        assert result.rows == [
            {"id": "W1", "url": "https://example.com/hook", "signingSecret": None, "httpHeaders": None}
        ]
        assert result.session_options
        assert all(options["capture"] is False for options in result.session_options)


class TestIncremental:
    def test_future_watermark_is_clamped_to_now(self) -> None:
        # A watermark ahead of the clock would filter out every submission, syncing nothing forever.
        future = datetime.now(UTC) + timedelta(days=30)

        def script(request: RecordedRequest) -> ScriptedResponse:
            if "/submissions" in request.path:
                return _resp({"submissions": [], "hasMore": False})
            return _page([{"id": "F1"}])

        result = _driver().run(
            "submissions",
            script,
            should_use_incremental_field=True,
            db_incremental_field_last_value=future,
            incremental_field="submittedAt",
        )

        submissions = [request for request in result.requests if "/submissions" in request.path]
        start_date = submissions[0].param("startDate")
        assert start_date is not None
        assert start_date < future.strftime("%Y-%m-%dT%H:%M:%SZ")


class TestRetryClassification:
    @parameterized.expand([(429,), (500,), (503,)])
    def test_transient_status_is_retried(self, status: int) -> None:
        responses = {FORMS_PAGE_1: [_resp({"error": "later"}, status=status), _page([{"id": "F1"}])]}
        result = _driver().run("forms", _by_url(responses))
        assert result.rows == [{"id": "F1"}]

    @parameterized.expand([(401,), (403,)])
    def test_credential_error_fails_loud(self, status: int) -> None:
        responses = {FORMS_PAGE_1: [_resp({"error": "nope"}, status=status)]}
        result = _driver().run("forms", _by_url(responses))
        assert isinstance(result.raised, requests.HTTPError)


class TestVersionPin:
    @parameterized.expand([(version,) for version in TallySource.supported_versions])
    def test_supported_version_is_accepted_by_tally(self, version: str) -> None:
        assert version in TALLY_ACCEPTED_VERSIONS

    @parameterized.expand(
        [
            ("unpinned", None, TallySource.default_version),
            ("pinned_2025_02_01", TALLY_API_VERSION_2025_02_01, TALLY_API_VERSION_2025_02_01),
        ]
    )
    def test_credential_probe_sends_the_resolved_version(
        self, _name: str, api_version: str | None, expected_header: str
    ) -> None:
        with scripted_network([_page([])]) as network:
            ok, error = TallySource().validate_credentials(TallySourceConfig(api_key="key"), 1, api_version=api_version)
        assert (ok, error) == (True, None)
        assert [request.headers.get(TALLY_VERSION_HEADER) for request in network.requests_log] == [expected_header]
