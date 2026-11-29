from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.anthropic._config import AnthropicSourceConfig
from products.warehouse_sources.sources.anthropic.anthropic import (
    ANALYTICS_ACCESS_MISSING,
    ANALYTICS_USAGE_COST_ACCESS_MISSING,
    ANTHROPIC_VERSION_2023_06_01,
    ANTHROPIC_VERSION_2026_10_21,
    INVALID_ADMIN_KEY_MESSAGE,
    PLUGIN_ACCESS_MISSING,
    SPEND_LIMIT_ACCESS_MISSING,
    STANDARD_KEY_MESSAGE,
    VALIDATION_UNREACHABLE_MESSAGE,
    AnthropicResumeConfig,
    _analytics_windows,
    _claude_code_start_day,
    _flatten_analytics_artifact_activity,
    _flatten_analytics_chat_project,
    _flatten_analytics_entity_usage,
    _flatten_analytics_user_activity,
    _flatten_rbac_role_permission,
    check_analytics_access,
    check_analytics_usage_cost_access,
    check_plugin_access,
    check_spend_limit_access,
    validate_credentials,
)
from products.warehouse_sources.sources.anthropic.settings import (
    ANALYTICS_COST_PATH,
    ANALYTICS_ENGAGEMENT_LAG_DAYS,
    ANALYTICS_PATH_PREFIX,
    ANALYTICS_USAGE_COST_BETA,
    ANALYTICS_USAGE_PATH,
    ANTHROPIC_ENDPOINTS,
    COST_REPORT_PAGE_BUCKETS,
    PLUGIN_MARKETPLACES_PATH,
    PLUGINS_BETA,
    PLUGINS_PAGE_SIZE,
    PLUGINS_PATH,
    RBAC_GROUPS_PATH,
    RBAC_ROLES_PATH,
    SPEND_LIMIT_INCREASE_REQUESTS_PATH,
    SPEND_LIMIT_READS_BETA,
    SPEND_LIMITS_PATH,
    USAGE_GROUP_BY_FALLBACKS,
)
from products.warehouse_sources.sources.anthropic.source import AnthropicSource
from products.warehouse_sources.sources.sdk import RESTClientRetryableError
from products.warehouse_sources.sources.sdk.internals import source_items_are_framework_output
from products.warehouse_sources.sources.sdk.testing import (
    ScriptedResponse,
    SourceDriver,
    error_message_matches,
    scripted_network,
)


def _driver() -> SourceDriver:
    return SourceDriver(AnthropicSource(), AnthropicSourceConfig(api_key="sk-ant-admin-test"))


def _entity_page(items: list[dict[str, Any]], *, has_more: bool, last_id: str | None) -> ScriptedResponse:
    return ScriptedResponse(json={"data": items, "has_more": has_more, "first_id": None, "last_id": last_id})


def _report_page(buckets: list[dict[str, Any]], *, has_more: bool, next_page: str | None) -> ScriptedResponse:
    return ScriptedResponse(json={"data": buckets, "has_more": has_more, "next_page": next_page})


def _usage_page(
    starting_at: str, ending_at: str, *, rows: int = 0, has_more: bool = True, next_page: str | None = None
) -> ScriptedResponse:
    # One bucket stands in for a page: the walk only reads where the last bucket of a page ends.
    results = [{"workspace_id": f"wrkspc_{index}"} for index in range(rows)]
    bucket = {"starting_at": starting_at, "ending_at": ending_at, "results": results}
    return _report_page([bucket], has_more=has_more, next_page=next_page if has_more else None)


_OVERFLOW = ScriptedResponse(status=400, json={"error": {"type": "invalid_request_error"}})
_RATE_LIMITED = ScriptedResponse(status=429, headers={"Retry-After": "3600"})


def _usage_requests(result: Any) -> list[tuple[str | None, str | None, str | None, int]]:
    steps = [tuple(group_by) for group_by in USAGE_GROUP_BY_FALLBACKS]
    return [
        (
            request.param("starting_at"),
            request.param("page"),
            request.param("limit"),
            steps.index(tuple(request.query.get("group_by[]", ()))),
        )
        for request in result.requests
    ]


class TestReportParams:
    def test_cost_report_pages_at_the_bucket_max(self) -> None:
        # Every page is one request against a per-organization rate limit, so leaving the cost
        # report on the API's default page walks history in four times as many requests.
        assert ANTHROPIC_ENDPOINTS["cost_report"].limit == COST_REPORT_PAGE_BUCKETS == 31

    def test_usage_group_by_fallbacks_narrow_to_nothing(self) -> None:
        # The list is walked in order when the API rejects a query, so each step must be strictly
        # narrower than the last and the final one must be a query the endpoint cannot refuse.
        steps = list(zip(USAGE_GROUP_BY_FALLBACKS, USAGE_GROUP_BY_FALLBACKS[1:]))
        assert steps and all(set(later) < set(earlier) for earlier, later in steps)
        assert USAGE_GROUP_BY_FALLBACKS[-1] == []


class TestReportPagination:
    def test_follows_next_page_until_has_more_false(self) -> None:
        result = _driver().run(
            "cost_report",
            [
                _report_page(
                    [{"starting_at": "d1", "ending_at": "d2", "results": [{"model": "a"}]}],
                    has_more=True,
                    next_page="PAGE2",
                ),
                _report_page(
                    [{"starting_at": "d2", "ending_at": "d3", "results": [{"model": "b"}]}],
                    has_more=False,
                    next_page=None,
                ),
            ],
        )

        assert result.raised is None
        assert [r["model"] for r in result.rows] == ["a", "b"]
        # Second request must carry the page token from the first response; the first must not.
        assert result.params("page") == [None, "PAGE2"]
        # Checkpoint saved after the first page was yielded, pointing at the next page.
        assert result.saved_states == [AnthropicResumeConfig(cursor="PAGE2")]
        assert result.committed_states == [AnthropicResumeConfig(cursor="PAGE2")]

    def test_stops_when_has_more_false_even_with_next_page_token(self) -> None:
        # `has_more` is the authoritative stop signal — a stray token on the final page must not
        # trigger an extra request.
        result = _driver().run(
            "cost_report",
            [
                _report_page(
                    [{"starting_at": "d1", "ending_at": "d2", "results": [{"model": "a"}]}],
                    has_more=False,
                    next_page="STRAY",
                ),
            ],
        )

        assert result.raised is None
        assert len(result.rows) == 1
        assert len(result.requests) == 1
        assert result.saved_states == []


class TestEntityPagination:
    def test_organization_object_body_becomes_one_row(self) -> None:
        org = {"id": "12345678-1234-5678-1234-567812345678", "name": "Example Org", "type": "organization"}
        result = _driver().run("organization", [ScriptedResponse(json=org)])

        assert result.raised is None
        assert result.rows == [org]
        assert len(result.requests) == 1
        # The endpoint takes no list parameters.
        assert result.requests[0].query == {}

    def test_resumes_from_saved_after_id(self) -> None:
        result = _driver().run(
            "users",
            [_entity_page([{"id": "user_6"}], has_more=False, last_id="user_6")],
            resume_state=AnthropicResumeConfig(cursor="user_5"),
        )

        assert result.raised is None
        assert result.params("after_id") == ["user_5"]

    def test_api_keys_flatten_created_by(self) -> None:
        result = _driver().run(
            "api_keys",
            [
                _entity_page(
                    [{"id": "apikey_1", "created_by": {"id": "user_1", "type": "user"}}],
                    has_more=False,
                    last_id="apikey_1",
                )
            ],
        )

        assert result.raised is None
        assert result.rows[0]["created_by_id"] == "user_1"
        assert result.rows[0]["created_by_type"] == "user"
        assert "created_by" not in result.rows[0]


class TestWorkspaceMembersFanOut:
    def test_saved_state_shapes_still_parse(self) -> None:
        # ResumableSourceManager._load_json does dataclass(**saved) — every historical shape must
        # keep parsing after the migration.
        assert AnthropicResumeConfig(
            **cast("dict[str, Any]", {"cursor": "PAGE2", "workspace_id": None})
        ) == AnthropicResumeConfig(cursor="PAGE2")
        assert (
            AnthropicResumeConfig(**cast("dict[str, Any]", {"cursor": "u1", "workspace_id": "wrkspc_2"})).workspace_id
            == "wrkspc_2"
        )
        assert AnthropicResumeConfig(**cast("dict[str, Any]", {"fanout_state": {"completed": []}})).fanout_state == {
            "completed": []
        }


class TestRetries:
    def test_client_error_raises_without_retry(self) -> None:
        result = _driver().run("users", [ScriptedResponse(status=401, json={"error": "unauthorized"})])

        assert isinstance(result.raised, requests.HTTPError)
        assert len(result.requests) == 1


class TestUsageReportGroupByFallback:
    def test_rejected_query_is_retried_with_a_narrower_group_by(self) -> None:
        # The usage report 400s a query that groups more finely than it will serve. Narrowing must
        # keep the sync alive and still deliver rows, at the finest breakdown the API accepts.
        result = _driver().run(
            "usage_report",
            [
                ScriptedResponse(status=400, json={"error": "bad request"}),
                _report_page(
                    [{"starting_at": "2025-08-01T00:00:00Z", "results": [{"workspace_id": "wrkspc_1"}]}],
                    has_more=False,
                    next_page=None,
                ),
            ],
            incremental_field="starting_at",
            db_incremental_field_last_value=datetime(2025, 8, 1, tzinfo=UTC),
        )

        assert result.raised is None
        assert [r["workspace_id"] for r in result.rows] == ["wrkspc_1"]
        assert [request.query.get("group_by[]", ()) for request in result.requests] == [
            tuple(group_by) for group_by in USAGE_GROUP_BY_FALLBACKS[:2]
        ]
        # The pipeline gives the framework's safe points only to a `Resource`. Without them a run
        # that waits on a rate limit cannot hand off.
        assert result.response is not None
        assert source_items_are_framework_output(result.response.items())

    @parameterized.expand(
        [
            # Every fallback rejected: there is nothing narrower left to try.
            (
                "all_rejected",
                [ScriptedResponse(status=400, json={}) for _ in USAGE_GROUP_BY_FALLBACKS],
                len(USAGE_GROUP_BY_FALLBACKS),
            ),
            # A 404 is not the API refusing the breakdown, so narrowing must not paper over it.
            ("not_a_bad_request", [ScriptedResponse(status=404, json={})], 1),
        ]
    )
    def test_error_propagates_instead_of_narrowing(
        self, _name: str, responses: list[ScriptedResponse], expected_requests: int
    ) -> None:
        result = _driver().run(
            "usage_report",
            responses,
            incremental_field="starting_at",
            db_incremental_field_last_value=datetime(2025, 8, 1, tzinfo=UTC),
        )

        assert isinstance(result.raised, requests.HTTPError)
        assert len(result.requests) == expected_requests

    def test_rejection_after_rows_are_out_is_not_narrowed(self) -> None:
        # Narrowing mid-walk would mix two grains in the rows of one run, so once rows are out at the
        # smallest page the 400 has to fail the sync instead.
        result = _driver().run(
            "usage_report",
            [
                _report_page(
                    [{"starting_at": "2025-08-01T00:00:00Z", "results": [{"workspace_id": "wrkspc_1"}]}],
                    has_more=True,
                    next_page="page_2",
                ),
                ScriptedResponse(status=400, json={"error": "bad request"}),
            ],
            incremental_field="starting_at",
            db_incremental_field_last_value=datetime(2025, 8, 1, tzinfo=UTC),
        )

        assert isinstance(result.raised, requests.HTTPError)
        assert [row["workspace_id"] for row in result.rows] == ["wrkspc_1"]
        assert len(result.requests) == 2

    @parameterized.expand(
        [
            (
                "first_walk_shrinks_the_page_where_it_was_rejected",
                None,
                [
                    _usage_page("2023-01-01T00:00:00Z", "2023-02-01T00:00:00Z", next_page="P2"),
                    _OVERFLOW,
                    _usage_page("2023-02-01T00:00:00Z", "2023-02-08T00:00:00Z", rows=1, has_more=False),
                ],
                [
                    ("2023-01-01T00:00:00Z", None, "31", 0),
                    ("2023-01-01T00:00:00Z", "P2", "31", 0),
                    ("2023-02-01T00:00:00Z", None, "7", 0),
                ],
                1,
            ),
            (
                # Shrinking keeps the grain, so the buckets after the rejected page get the same ids.
                "first_walk_shrinks_the_page_after_rows_are_out",
                None,
                [
                    _usage_page("2023-01-01T00:00:00Z", "2023-02-01T00:00:00Z", rows=1, next_page="P2"),
                    _OVERFLOW,
                    _usage_page("2023-02-01T00:00:00Z", "2023-02-08T00:00:00Z", rows=1, has_more=False),
                ],
                [
                    ("2023-01-01T00:00:00Z", None, "31", 0),
                    ("2023-01-01T00:00:00Z", "P2", "31", 0),
                    ("2023-02-01T00:00:00Z", None, "7", 0),
                ],
                2,
            ),
            (
                "first_walk_narrows_the_group_by_once_the_page_is_small",
                None,
                [
                    _usage_page("2023-01-01T00:00:00Z", "2023-02-01T00:00:00Z", next_page="P2"),
                    _OVERFLOW,
                    _OVERFLOW,
                    _usage_page("2023-02-01T00:00:00Z", "2023-02-08T00:00:00Z", rows=1, has_more=False),
                ],
                [
                    ("2023-01-01T00:00:00Z", None, "31", 0),
                    ("2023-01-01T00:00:00Z", "P2", "31", 0),
                    ("2023-02-01T00:00:00Z", None, "7", 0),
                    ("2023-02-01T00:00:00Z", None, "7", 1),
                ],
                1,
            ),
            (
                "incremental_walk_narrows_the_group_by_where_it_was_rejected",
                datetime(2025, 8, 1, tzinfo=UTC),
                [
                    _usage_page("2025-08-01T00:00:00Z", "2025-08-08T00:00:00Z", next_page="P2"),
                    _OVERFLOW,
                    _usage_page("2025-08-08T00:00:00Z", "2025-08-15T00:00:00Z", rows=1, has_more=False),
                ],
                [
                    ("2025-08-01T00:00:00Z", None, "7", 0),
                    ("2025-08-01T00:00:00Z", "P2", "7", 0),
                    ("2025-08-08T00:00:00Z", None, "7", 1),
                ],
                1,
            ),
        ]
    )
    def test_a_rejected_page_continues_from_where_the_walk_reached(
        self,
        _name: str,
        watermark: datetime | None,
        responses: list[ScriptedResponse],
        expected_requests: list[tuple[str | None, str | None, str | None, int]],
        expected_rows: int,
    ) -> None:
        # Restarting at the run's start re-walks every empty page before the first busy one, and the
        # report's hour-long rate limit stops the run before it gets back there.
        result = _driver().run(
            "usage_report",
            responses,
            incremental_field="starting_at",
            db_incremental_field_last_value=watermark,
        )

        assert result.raised is None
        assert _usage_requests(result) == expected_requests
        assert len(result.rows) == expected_rows

    def test_a_retry_resumes_at_the_page_and_group_by_the_walk_reached(self) -> None:
        first = _driver().run(
            "usage_report",
            [
                _usage_page("2023-01-01T00:00:00Z", "2023-02-01T00:00:00Z", next_page="P2"),
                _OVERFLOW,
                _OVERFLOW,
                _usage_page("2023-02-01T00:00:00Z", "2023-02-08T00:00:00Z", next_page="P3"),
                _RATE_LIMITED,
            ],
            incremental_field="starting_at",
        )
        assert isinstance(first.raised, RESTClientRetryableError)

        retry = _driver().run(
            "usage_report",
            [_usage_page("2023-02-08T00:00:00Z", "2023-02-15T00:00:00Z", rows=1, has_more=False)],
            resume_state=first.final_state,
            incremental_field="starting_at",
        )

        assert retry.raised is None
        assert _usage_requests(retry) == [("2023-02-08T00:00:00Z", None, "7", 1)]
        assert len(retry.rows) == 1


class TestValidateCredentials:
    @parameterized.expand(
        [
            ("ok", "sk-ant-admin-test", 200, (True, None)),
            ("forbidden_scope", "sk-ant-admin-test", 403, (True, None)),
            ("unauthorized", "sk-ant-admin-test", 401, (False, INVALID_ADMIN_KEY_MESSAGE)),
            ("standard_key", "sk-ant-api03-test", 401, (False, STANDARD_KEY_MESSAGE)),
            ("server_error", "sk-ant-admin-test", 503, (False, VALIDATION_UNREACHABLE_MESSAGE)),
        ]
    )
    def test_status_mapping(self, _name: str, api_key: str, status: int, expected: tuple[bool, str | None]) -> None:
        # 403 is accepted at create time (real key, unprobed scope); 401 means a bad key.
        with scripted_network([ScriptedResponse(status=status)]) as network:
            assert validate_credentials(api_key, ANTHROPIC_VERSION_2026_10_21) == expected
        assert network.requests_log[0].path == "/v1/organizations/users"
        assert network.requests_log[0].param("limit") == "1"


class TestNonRetryableErrors:
    @parameterized.expand(
        [
            (
                "long_retry_after",
                "RESTClientRetryableError: HTTP 429 for https://api.anthropic.com/v1/organizations/usage_report/claude_code"
                " (the server asked for a wait of 3600 seconds)",
            ),
            (
                "retry_budget_spent",
                "RESTClientRetryableError: HTTP 429 for https://api.anthropic.com/v1/organizations/usage_report/messages",
            ),
        ]
    )
    def test_exhausted_rate_limit_stays_retryable_with_shared_limit_guidance(
        self, _name: str, observed_error: str
    ) -> None:
        source = AnthropicSource()
        assert not error_message_matches(observed_error, source.get_non_retryable_errors().keys())
        messages = [
            message
            for pattern, message in source.get_retry_exhausted_errors().items()
            if error_message_matches(observed_error, [pattern])
        ]
        assert messages and "Pause other tools" in messages[0]


def _cc_record(actor_email: str = "dev@example.com") -> dict[str, Any]:
    return {
        "date": "2025-09-01T00:00:00Z",
        "organization_id": "org_1",
        "actor": {"type": "user_actor", "email_address": actor_email},
        "customer_type": "subscription",
        "terminal_type": "vscode",
        "core_metrics": {
            "num_sessions": 1,
            "lines_of_code": {"added": 1, "removed": 0},
            "commits_by_claude_code": 0,
            "pull_requests_by_claude_code": 0,
        },
        "tool_actions": {},
        "model_breakdown": [
            {"model": "claude-opus-4-8", "tokens": {"input": 1}, "estimated_cost": {"amount": "1", "currency": "USD"}}
        ],
    }


def _cc_page(records: list[dict[str, Any]], *, has_more: bool, next_page: str | None) -> ScriptedResponse:
    return ScriptedResponse(json={"data": records, "has_more": has_more, "next_page": next_page})


def _midnight(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=UTC)


class TestClaudeCodeStartDay:
    @parameterized.expand(
        [
            ("datetime", datetime(2026, 3, 4, 12, 0, 0, tzinfo=UTC)),
            ("rfc3339_string", "2026-03-04T12:00:00Z"),
            ("bare_date_string", "2026-03-04"),
            ("date", date(2026, 3, 4)),
        ]
    )
    def test_incremental_watermark_resolves_to_calendar_day(self, _name: str, watermark: Any) -> None:
        assert _claude_code_start_day(watermark) == date(2026, 3, 4)


class TestClaudeCodeDayFanOut:
    def test_model_breakdown_endpoint_explodes_per_model(self) -> None:
        today = datetime.now(UTC).date()
        record = _cc_record()
        record["model_breakdown"] = [
            {"model": "m1", "tokens": {"input": 1}, "estimated_cost": {"amount": "1", "currency": "USD"}},
            {"model": "m2", "tokens": {"input": 2}, "estimated_cost": {"amount": "2", "currency": "USD"}},
        ]
        result = _driver().run(
            "claude_code_model_breakdown",
            [_cc_page([record], has_more=False, next_page=None)],
            incremental_field="date",
            db_incremental_field_last_value=_midnight(today),
        )
        assert result.raised is None
        assert sorted(r["model"] for r in result.rows) == ["m1", "m2"]

    def test_paginates_within_a_day(self) -> None:
        today = datetime.now(UTC).date()
        result = _driver().run(
            "claude_code_analytics",
            [
                _cc_page([_cc_record("a@x.com")], has_more=True, next_page="P2"),
                _cc_page([_cc_record("b@x.com")], has_more=False, next_page=None),
            ],
            incremental_field="date",
            db_incremental_field_last_value=_midnight(today),
        )
        assert result.raised is None
        assert {r["actor_email_address"] for r in result.rows} == {"a@x.com", "b@x.com"}
        assert result.params("page") == [None, "P2"]
        assert result.params("starting_at") == [today.isoformat(), today.isoformat()]

    def test_resumes_from_saved_day_and_page_cursor(self) -> None:
        today = datetime.now(UTC).date()
        result = _driver().run(
            "claude_code_analytics",
            [_cc_page([_cc_record()], has_more=False, next_page=None)],
            resume_state=AnthropicResumeConfig(day_fanout_state={"date": today.isoformat(), "cursor": "P2"}),
            incremental_field="date",
            db_incremental_field_last_value=_midnight(today),
        )
        assert result.raised is None
        assert len(result.rows) == 1
        assert result.params("page") == ["P2"]
        assert result.params("starting_at") == [today.isoformat()]

    def test_fails_at_once_with_the_delay_when_a_rate_limit_asks_for_an_hour(self) -> None:
        today = datetime.now(UTC).date()
        result = _driver().run(
            "claude_code_analytics",
            [ScriptedResponse(status=429, headers={"Retry-After": "3600"})],
            incremental_field="date",
            db_incremental_field_last_value=_midnight(today),
        )
        assert isinstance(result.raised, RESTClientRetryableError)
        assert result.raised.retry_after == 3600
        assert len(result.requests) == 1


class TestRetiredEndpoint:
    def test_a_dropped_endpoint_fails_non_retryably(self) -> None:
        # A schema row discovered before an endpoint was dropped still names it, and its schedule
        # keeps firing. The run must fail with a message the source classifies as non-retryable, so
        # it disables the schema and pauses the schedule instead of retrying a KeyError forever.
        result = _driver().run("service_accounts", [])
        assert isinstance(result.raised, ValueError)
        assert error_message_matches(str(result.raised), AnthropicSource().get_non_retryable_errors().keys())


def _analytics_page(rows: list[dict[str, Any]], *, next_page: str | None) -> ScriptedResponse:
    # `/organizations/analytics/users` sends no `has_more`: a null `next_page` is the last page.
    return ScriptedResponse(json={"data": rows, "next_page": next_page})


def _activity_record(email: str = "dev@example.com") -> dict[str, Any]:
    return {
        "user": {"id": "user_1", "email_address": email, "type": "user"},
        "chat_metrics": {"message_count": 7, "distinct_conversation_count": 2},
        "claude_code_metrics": {
            "core_metrics": {"commit_count": 3, "lines_of_code": {"added_count": 120, "removed_count": 30}},
            "tool_actions": {"edit_tool": {"accepted_count": 10, "rejected_count": 2}},
        },
        "office_metrics": {"excel": {"message_count": 1}},
        "web_search_count": 4,
    }


def _user_report_row(user_id: str = "user_1", starting_at: str = "2026-03-04T00:00:00Z") -> dict[str, Any]:
    return {
        "actor": {
            "user_id": user_id,
            "email": "dev@example.com",
            "name": "Dev",
            "deleted": False,
            "type": "user_actor",
        },
        "starting_at": starting_at,
        "ending_at": "2026-03-05T00:00:00Z",
        "amount": "41280.000000",
        "list_amount": "51600.000000",
        "currency": "USD",
        "requests": 128,
        "uncached_input_tokens": 1284500,
        "cache_read_input_tokens": 3200000,
        "cache_creation": {"ephemeral_1h_input_tokens": 1000, "ephemeral_5m_input_tokens": 500},
        "output_tokens": 891000,
        "total_tokens": 5377000,
        "server_tool_use": {"web_search_requests": 10},
    }


class TestAnalyticsWindows:
    @parameterized.expand(
        [
            ("datetime", datetime(2026, 3, 4, 12, 0, 0, tzinfo=UTC)),
            ("rfc3339_string", "2026-03-04T12:00:00Z"),
            ("date", date(2026, 3, 4)),
        ]
    )
    def test_incremental_watermark_starts_the_fan_out(self, _name: str, watermark: Any) -> None:
        config = ANTHROPIC_ENDPOINTS["analytics_user_cost"]
        windows = _analytics_windows(config, watermark, date(2026, 3, 6))
        assert [w.start for w in windows] == [date(2026, 3, 4), date(2026, 3, 5), date(2026, 3, 6)]
        # The report endpoints take an exclusive end, so each window covers exactly its own day.
        assert windows[0].end == date(2026, 3, 5)


class TestFlattenAnalyticsRows:
    def test_activity_flattens_product_blocks_and_stamps_the_day(self) -> None:
        row = _flatten_analytics_user_activity(date(2026, 3, 4), _activity_record())
        # The record carries no day, so the requested day is the only source for it.
        assert row["date"] == "2026-03-04T00:00:00Z"
        assert row["user_id"] == "user_1"
        assert row["user_email_address"] == "dev@example.com"
        assert row["chat_message_count"] == 7
        assert row["claude_code_core_metrics_lines_of_code_added_count"] == 120
        assert row["claude_code_tool_actions_edit_tool_accepted_count"] == 10
        assert row["office_excel_message_count"] == 1
        assert row["web_search_count"] == 4
        assert "user" not in row


def _dimension_row(starting_at: str, **group: Any) -> dict[str, Any]:
    # The report sends every dimension key and leaves the ones not requested null.
    return {
        "starting_at": starting_at,
        "ending_at": "2026-03-05T00:00:00Z",
        "group": {"speed": None, "session_id": None, **group},
        "cost": {"amount": "120.5", "list_amount": "150", "currency": "USD", "requests": None},
        "usage": {
            "uncached_input_tokens": 10,
            "cache_read_input_tokens": 20,
            "cache_creation": {"ephemeral_1h_input_tokens": 1, "ephemeral_5m_input_tokens": 2},
            "output_tokens": 30,
            "requests": 4,
            "server_tool_use": {"web_search_requests": 5},
            "total_tokens": 63,
        },
    }


class TestAnalyticsFanOut:
    @parameterized.expand(
        [
            ("analytics_user_cost", "bucket_width", (), None),
            ("analytics_user_usage", "bucket_width", (), None),
            # The dimensional reports name the bucket param differently, take a group_by, and reject a
            # request without their beta header.
            (
                "analytics_cost",
                "time_bucket_width",
                ("actor_type", "api_key_id", "workspace_id", "model", "product", "cost_type", "token_type"),
                ANALYTICS_USAGE_COST_BETA,
            ),
            (
                "analytics_usage",
                "time_bucket_width",
                ("actor_type", "api_key_id", "workspace_id", "model", "product"),
                ANALYTICS_USAGE_COST_BETA,
            ),
        ]
    )
    def test_report_requests_carry_a_single_day_range_and_daily_buckets(
        self, endpoint: str, bucket_param: str, group_by: tuple[str, ...], beta: str | None
    ) -> None:
        today = datetime.now(UTC).date()
        result = _driver().run(
            endpoint,
            [_report_page([_user_report_row()], has_more=False, next_page=None)],
            incremental_field="starting_at",
            db_incremental_field_last_value=_midnight(today),
        )
        assert result.raised is None
        # A row only carries its own starting_at when a bucket width is set, and the range has to be
        # one day wide so a row's day is unambiguous and rows arrive in ascending day order.
        assert result.params("starting_at") == [f"{today.isoformat()}T00:00:00Z"]
        assert result.params("ending_at") == [f"{(today + timedelta(days=1)).isoformat()}T00:00:00Z"]
        assert result.params(bucket_param) == ["1d"]
        assert result.requests[0].query.get("group_by[]", ()) == group_by
        assert result.requests[0].headers.get("anthropic-beta") == beta

    @parameterized.expand(
        [
            ("analytics_cost", {"token_type": "output_tokens"}, {"token_type": "uncached_input_tokens"}),
            ("analytics_usage", {"model": "claude-opus-5-5"}, {"model": "claude-sonnet-5-5"}),
        ]
    )
    def test_dimension_rows_on_one_day_get_distinct_keys(
        self, endpoint: str, first_group: dict[str, Any], second_group: dict[str, Any]
    ) -> None:
        today = datetime.now(UTC).date()
        day = f"{today.isoformat()}T00:00:00Z"
        rows = [
            _dimension_row(day, product="claude_code", **first_group),
            _dimension_row(day, product="claude_code", **second_group),
        ]
        result = _driver().run(
            endpoint,
            [_report_page(rows, has_more=False, next_page=None)],
            incremental_field="starting_at",
            db_incremental_field_last_value=_midnight(today),
        )
        assert result.raised is None
        assert len({row["id"] for row in result.rows}) == 2
        row = result.rows[0]
        assert row["product"] == "claude_code"
        # Only the requested dimensions become columns.
        assert "speed" not in row and "group" not in row
        if endpoint == "analytics_cost":
            assert (row["amount"], row["list_amount"]) == ("120.5", "150")
        else:
            assert (row["total_tokens"], row["cache_creation_ephemeral_1h_input_tokens"]) == (63, 1)

    def test_resumes_from_the_saved_day(self) -> None:
        today = datetime.now(UTC).date()
        last_day = today - timedelta(days=ANALYTICS_ENGAGEMENT_LAG_DAYS)
        result = _driver().run(
            "analytics_user_activity",
            [_analytics_page([_activity_record()], next_page=None)],
            resume_state=AnthropicResumeConfig(analytics_window_state={"start": last_day.isoformat()}),
            incremental_field="date",
            db_incremental_field_last_value=_midnight(today - timedelta(days=30)),
        )
        assert result.raised is None
        assert result.params("date") == [last_day.isoformat()]


class TestAnalyticsAccessProbe:
    @parameterized.expand(
        [
            ("granted", 200, None),
            ("scope_missing", 403, ANALYTICS_ACCESS_MISSING),
            ("route_absent_off_enterprise", 404, ANALYTICS_ACCESS_MISSING),
            # A bad key is reported once for the whole source by validate_credentials.
            ("bad_key", 401, None),
            # A blip during schema discovery must not hide a table the customer can sync.
            ("throttled", 429, None),
            ("server_error", 500, None),
        ]
    )
    def test_status_mapping(self, _name: str, status: int, expected: str | None) -> None:
        with scripted_network([ScriptedResponse(status=status, json={})]) as network:
            assert check_analytics_access("sk-ant-admin-test", ANTHROPIC_VERSION_2026_10_21) == expected
        assert network.requests_log[0].path == f"{ANALYTICS_PATH_PREFIX}users"


class TestSpendLimitAndUsageCostAccessProbes:
    @parameterized.expand(
        [
            ("spend_limits_granted", check_spend_limit_access, 200, None),
            ("spend_limits_scope_missing", check_spend_limit_access, 403, SPEND_LIMIT_ACCESS_MISSING),
            # A Claude Console organization answers 400 organization_type_not_supported.
            ("spend_limits_console_org", check_spend_limit_access, 400, SPEND_LIMIT_ACCESS_MISSING),
            ("usage_cost_granted", check_analytics_usage_cost_access, 200, None),
            ("usage_cost_denied", check_analytics_usage_cost_access, 403, ANALYTICS_USAGE_COST_ACCESS_MISSING),
            ("usage_cost_throttled", check_analytics_usage_cost_access, 429, None),
            ("plugins_granted", check_plugin_access, 200, None),
            ("plugins_scope_missing", check_plugin_access, 403, PLUGIN_ACCESS_MISSING),
            ("plugins_route_absent", check_plugin_access, 404, PLUGIN_ACCESS_MISSING),
            ("plugins_console_org", check_plugin_access, 400, PLUGIN_ACCESS_MISSING),
            ("plugins_throttled", check_plugin_access, 429, None),
        ]
    )
    def test_status_mapping(self, _name: str, probe: Any, status: int, expected: str | None) -> None:
        with scripted_network([ScriptedResponse(status=status, json={})]) as network:
            assert probe("sk-ant-admin-test", ANTHROPIC_VERSION_2026_10_21) == expected
        request = network.requests_log[0]
        if probe is check_spend_limit_access:
            assert request.path == f"{SPEND_LIMITS_PATH}/effective"
        elif probe is check_plugin_access:
            # Without the beta header every key gets a 404, which would read as denied.
            assert request.path == PLUGIN_MARKETPLACES_PATH
            assert request.headers.get("anthropic-beta") == PLUGINS_BETA
        else:
            # Without the beta header the report answers 400 for every key, which would read as granted.
            assert request.path == ANALYTICS_USAGE_PATH
            assert request.headers.get("anthropic-beta") == ANALYTICS_USAGE_COST_BETA
            assert request.param("starting_at") is not None


class TestSpendLimitTables:
    def test_spend_limits_send_the_beta_header_and_flatten_the_scope(self) -> None:
        limit = {
            "id": "spl_1",
            "type": "spend_limit",
            "amount": "50000",
            "currency": "USD",
            "is_enabled": True,
            "period": "monthly",
            "scope": {"type": "rbac_group", "rbac_group_id": "rbac_group_1"},
            "created_at": "2026-09-01T00:00:00Z",
            "updated_at": "2026-09-02T00:00:00Z",
        }
        result = _driver().run(
            "spend_limits",
            [_token_page([limit], has_more=True, next_page="p2"), _token_page([], has_more=False, next_page=None)],
        )
        assert result.raised is None
        assert result.params("page") == [None, "p2"]
        assert {r.headers.get("anthropic-beta") for r in result.requests} == {SPEND_LIMIT_READS_BETA}
        row = result.rows[0]
        assert (row["scope_type"], row["scope_rbac_group_id"]) == ("rbac_group", "rbac_group_1")
        assert "scope" not in row

    def test_effective_rows_are_keyed_per_member_and_period(self) -> None:
        def effective(user_id: str, period: str) -> dict[str, Any]:
            return {
                "actor": {
                    "type": "user_actor",
                    "user_id": user_id,
                    "email_address": "dev@example.com",
                    "deleted": False,
                },
                "amount": "50000",
                "currency": "USD",
                "period": period,
                "period_to_date_spend": "12050.5",
                "scope": {"type": "user", "user_id": user_id},
                "source": {"type": "organization"},
                "spend_limit_id": "spl_org",
            }

        rows = [effective("user_1", "monthly"), effective("user_1", "daily"), effective("user_2", "monthly")]
        # The effective report sends no `has_more`: a null `next_page` is the last page.
        result = _driver().run("spend_limits_effective", [ScriptedResponse(json={"data": rows, "next_page": None})])
        assert result.raised is None
        # Members inherit the same spend limit, so its id cannot be the key.
        assert len({row["id"] for row in result.rows}) == 3
        row = result.rows[0]
        assert (row["actor_user_id"], row["scope_type"], row["source_type"]) == ("user_1", "user", "organization")
        assert row["period_to_date_spend"] == "12050.5"
        assert result.requests[0].headers.get("anthropic-beta") is None

    def test_increase_requests_flatten_actors_and_drop_the_summary_actor(self) -> None:
        requester = {
            "type": "user_actor",
            "user_id": "user_1",
            "email_address": "dev@example.com",
            "name": "Dev",
            "deleted": False,
        }
        pending = {
            "id": "slir_1",
            "type": "spend_limit_increase_request",
            "actor": requester,
            "created_at": "2026-10-01T00:00:00Z",
            "period": "monthly",
            "resolved_at": None,
            "resolved_by": None,
            "spend_summary": {
                "actor": requester,
                "amount": "50000",
                "currency": "USD",
                "period": "monthly",
                "period_to_date_spend": "49000.25",
                "scope": {"type": "user", "user_id": "user_1"},
                "source": {"type": "seat_tier", "seat_tier": "premium"},
                "spend_limit_id": "spl_1",
            },
            "status": "pending",
        }
        approved = {
            **pending,
            "id": "slir_2",
            "resolved_at": "2026-10-02T00:00:00Z",
            "resolved_by": {"type": "scoped_api_key_actor", "scoped_api_key_id": "key_1"},
            "spend_summary": None,
            "status": "approved",
        }
        result = _driver().run(
            "spend_limit_increase_requests",
            [
                ScriptedResponse(json={"data": [pending], "next_page": "p2"}),
                ScriptedResponse(json={"data": [approved], "next_page": None}),
            ],
        )
        assert result.raised is None
        assert result.params("page") == [None, "p2"]
        assert {r.path for r in result.requests} == {SPEND_LIMIT_INCREASE_REQUESTS_PATH}
        assert result.requests[0].headers.get("anthropic-beta") is None
        pending_row, approved_row = result.rows
        assert (pending_row["actor_user_id"], pending_row["spend_summary_period_to_date_spend"]) == (
            "user_1",
            "49000.25",
        )
        assert pending_row["spend_summary_source_seat_tier"] == "premium"
        assert not any(key.startswith("spend_summary_actor") for key in pending_row)
        assert approved_row["resolved_by_scoped_api_key_id"] == "key_1"


class TestPluginAndRateLimitTables:
    @parameterized.expand(
        [
            # The plugin list rejects a limit above 100.
            ("plugins", PLUGINS_PATH, PLUGINS_PAGE_SIZE, PLUGINS_BETA),
            ("plugin_marketplaces", PLUGIN_MARKETPLACES_PATH, 1000, PLUGINS_BETA),
            ("rate_limits", "/v1/organizations/rate_limits", 1000, None),
        ]
    )
    def test_requests_follow_next_page_with_the_endpoint_limit_and_beta(
        self, endpoint: str, path: str, limit: int, beta: str | None
    ) -> None:
        item = {"id": f"{endpoint}_1", "created_at": "2026-10-01T00:00:00Z"}
        # A plugin page may hold no rows while `next_page` is still set, and none of these send `has_more`.
        result = _driver().run(
            endpoint,
            [
                ScriptedResponse(json={"data": [], "next_page": "p2"}),
                ScriptedResponse(json={"data": [item], "next_page": None}),
            ],
        )
        assert result.raised is None
        assert result.params("page") == [None, "p2"]
        assert {r.path for r in result.requests} == {path}
        assert {r.param("limit") for r in result.requests} == {str(limit)}
        assert {r.headers.get("anthropic-beta") for r in result.requests} == {beta}
        assert [row["id"] for row in result.rows] == [f"{endpoint}_1"]

    @parameterized.expand(
        [
            (
                "rate_limits",
                {
                    "id": "rl_1",
                    "type": "rate_limit",
                    "group": {"type": "model_group", "id": "rlg_1", "display_name": "Claude Sonnet 4.x"},
                    "limits": [{"type": "requests_per_minute", "value": 4000}],
                    "models": ["claude-sonnet-4-5"],
                },
                {
                    "group_type": "model_group",
                    "group_id": "rlg_1",
                    "group_display_name": "Claude Sonnet 4.x",
                    "limits": [{"type": "requests_per_minute", "value": 4000}],
                    "models": ["claude-sonnet-4-5"],
                },
            ),
            (
                "plugins",
                {
                    "id": "plugin_1",
                    "type": "plugin",
                    "components": [{"type": "skill", "name": "review-pr", "description": None}],
                    "content_scan": {"status": "completed", "assessment": "pass", "reason": None},
                    "created_at": "2026-10-01T00:00:00Z",
                    "created_by": {"type": "api_actor", "api_key_id": "apikey_1"},
                    "owner": {"type": "user", "user_id": "user_1"},
                },
                {
                    "components": [{"type": "skill", "name": "review-pr", "description": None}],
                    "content_scan_assessment": "pass",
                    "created_by_api_key_id": "apikey_1",
                    "owner_type": "user",
                    "owner_user_id": "user_1",
                },
            ),
            (
                "plugin_marketplaces",
                {
                    "id": "marketplace_1",
                    "type": "plugin_marketplace",
                    "created_at": "2026-10-01T00:00:00Z",
                    "name": "manual",
                    "owner": {"type": "organization"},
                    "source": "manual",
                    "sync_status": None,
                },
                {"owner_type": "organization", "source": "manual", "sync_status": None},
            ),
        ]
    )
    def test_nested_objects_become_columns_and_lists_stay_whole(
        self, endpoint: str, item: dict[str, Any], expected: dict[str, Any]
    ) -> None:
        result = _driver().run(endpoint, [ScriptedResponse(json={"data": [item], "next_page": None})])
        assert result.raised is None
        row = result.rows[0]
        assert {key: row.get(key) for key in expected} == expected
        assert not {"group", "owner", "created_by", "content_scan"} & row.keys()


class TestAnalyticsNonRetryableError:
    def test_analytics_forbidden_reports_the_scope_not_admin_access(self) -> None:
        # Both the analytics pattern and the generic api.anthropic.com 403 match this error, and the
        # first matching entry supplies the message the customer reads.
        errors = AnthropicSource().get_non_retryable_errors()
        observed = f"403 Client Error: Forbidden for url: https://api.anthropic.com{ANALYTICS_PATH_PREFIX}users?limit=1"
        matched = [message for pattern, message in errors.items() if error_message_matches(observed, [pattern])]
        assert len(matched) == 2
        assert "read:analytics" in (matched[0] or "")


def _token_page(items: list[dict[str, Any]], *, has_more: bool, next_page: str | None) -> ScriptedResponse:
    # The RBAC group and role lists page with an opaque `page`/`next_page` token, not an after_id.
    return ScriptedResponse(json={"data": items, "has_more": has_more, "next_page": next_page})


class TestRbacFanOut:
    def test_a_role_that_belongs_to_another_organization_is_skipped(self) -> None:
        # Groups span the enterprise while the role catalog is per-organization, so a role the key
        # cannot read answers 404. Skip that role rather than failing the whole schema.
        result = _driver().run(
            "rbac_role_permissions",
            [
                _token_page([{"id": "rbac_role_1"}, {"id": "rbac_role_2"}], has_more=False, next_page=None),
                ScriptedResponse(status=404, json={"error": "not_found"}),
                _token_page(
                    [{"type": "rbac_role_permission", "action": "chat", "resource": {"type": "organization"}}],
                    has_more=False,
                    next_page=None,
                ),
            ],
        )

        assert result.raised is None
        assert [r["role_id"] for r in result.rows] == ["rbac_role_2"]


class TestFlattenRbacRolePermission:
    @parameterized.expand(
        [
            (
                "organization",
                {"type": "organization", "organization_id": "org-uuid"},
                {"organization_id": "org-uuid", "connector_id": None, "tool_name": None, "scope": None},
            ),
            (
                "connector_tool",
                {"type": "connector_tool", "connector_id": "mcpsrv_1", "tool_name": "search_tickets"},
                {
                    "organization_id": None,
                    "connector_id": "mcpsrv_1",
                    "tool_name": "search_tickets",
                    "scope": None,
                },
            ),
            (
                "connector_scope",
                {"type": "connector_scope", "connector_id": "mcpsrv_1", "scope": "read_scope_deadbeef"},
                {
                    "organization_id": None,
                    "connector_id": "mcpsrv_1",
                    "tool_name": None,
                    "scope": "read_scope_deadbeef",
                },
            ),
            (
                "all_connectors",
                {"type": "all_connectors"},
                {"organization_id": None, "connector_id": None, "tool_name": None, "scope": None},
            ),
        ]
    )
    def test_each_resource_tag_fills_only_its_own_identifiers(
        self, _name: str, resource: dict[str, Any], expected: dict[str, Any]
    ) -> None:
        row = _flatten_rbac_role_permission({"role_id": "rbac_role_1", "action": "use", "resource": resource})
        assert row["resource_type"] == resource["type"]
        assert {key: row[key] for key in expected} == expected


def _usage_breakdown_page(rows: list[dict[str, Any]], *, next_page: str | None) -> ScriptedResponse:
    # The connector/plugin/skill breakdowns send no `has_more`: a null `next_page` is the last page.
    return ScriptedResponse(json={"data": rows, "next_page": next_page})


class TestFlattenAnalyticsEntityUsage:
    _SKILL_ROW = {
        "skill_name": "writing-tests",
        "skill_display_name": "Writing tests",
        "distinct_user_count": 9,
        "invocation_count": 31,
        "chat_metrics": {"distinct_conversation_skill_used_count": 4},
        "office_metrics": {"excel": {"distinct_session_skill_used_count": 2}},
    }

    def test_stamps_the_requested_day_and_flattens_the_product_blocks(self) -> None:
        row = _flatten_analytics_entity_usage("skill_name", date(2026, 3, 4), self._SKILL_ROW)
        assert row["date"] == "2026-03-04T00:00:00Z"
        assert row["skill_name"] == "writing-tests"
        assert row["distinct_user_count"] == 9
        assert row["chat_distinct_conversation_skill_used_count"] == 4
        assert row["office_excel_distinct_session_skill_used_count"] == 2
        # The nested blocks must not survive as columns of their own.
        assert "chat_metrics" not in row and "office_metrics" not in row

    def test_id_differs_by_day_and_by_entity(self) -> None:
        same_day = _flatten_analytics_entity_usage("skill_name", date(2026, 3, 4), self._SKILL_ROW)
        next_day = _flatten_analytics_entity_usage("skill_name", date(2026, 3, 5), self._SKILL_ROW)
        other_skill = _flatten_analytics_entity_usage(
            "skill_name", date(2026, 3, 4), {**self._SKILL_ROW, "skill_name": "writing-skills"}
        )
        assert len({same_day["id"], next_day["id"], other_skill["id"]}) == 3


class TestFlattenAnalyticsProjectAndArtifact:
    @parameterized.expand(
        [
            ("creator_known", {"id": "user_1", "type": "user", "email_address": "dev@example.com"}),
            ("creator_gone", None),
        ]
    )
    def test_chat_project_keeps_creator_columns(self, _name: str, created_by: dict[str, Any] | None) -> None:
        row = _flatten_analytics_chat_project(
            date(2026, 3, 4), {"project_id": "claude_proj_1", "message_count": 3, "created_by": created_by}
        )
        assert "created_by" not in row
        assert row["created_by_id"] == (created_by or {}).get("id")
        assert row["created_by_email_address"] == (created_by or {}).get("email_address")

    def test_artifact_id_differs_by_shared_flag_and_type(self) -> None:
        base = {"artifact_type": "text/markdown", "is_shared": False, "artifacts_created_count": 2}
        day = date(2026, 3, 4)
        ids = {
            _flatten_analytics_artifact_activity(day, base)["id"],
            _flatten_analytics_artifact_activity(day, {**base, "is_shared": True})["id"],
            _flatten_analytics_artifact_activity(day, {**base, "artifact_type": "image/svg+xml"})["id"],
            _flatten_analytics_artifact_activity(date(2026, 3, 5), base)["id"],
        }
        assert len(ids) == 4


class TestAnalyticsBreakdownFanOut:
    @parameterized.expand(
        [
            ("analytics_connector_usage", "connector_name", "atlassian"),
            ("analytics_plugin_usage", "plugin_name", "serena"),
            ("analytics_skill_usage", "skill_name", "writing-tests"),
            ("analytics_chat_project_usage", "project_id", "claude_proj_1"),
            ("analytics_artifact_activity", "artifact_type", "text/markdown"),
        ]
    )
    def test_fans_out_one_dated_request_per_day(self, endpoint: str, name_field: str, name: str) -> None:
        today = datetime.now(UTC).date()
        watermark = _midnight(today - timedelta(days=ANALYTICS_ENGAGEMENT_LAG_DAYS + 1))
        result = _driver().run(
            endpoint,
            [_usage_breakdown_page([{name_field: name}], next_page=None) for _ in range(2)],
            incremental_field="date",
            db_incremental_field_last_value=watermark,
        )
        assert result.raised is None
        assert result.params("date") == [(watermark.date() + timedelta(days=i)).isoformat() for i in range(2)]
        assert [r["date"] for r in result.rows] == [
            f"{(watermark.date() + timedelta(days=i)).isoformat()}T00:00:00Z" for i in range(2)
        ]
        assert [r[name_field] for r in result.rows] == [name, name]
        # A row's day comes from the request, so the request must never carry a range.
        assert result.requests[0].param("starting_at") is None


class TestRbacNonRetryableErrors:
    @parameterized.expand(
        [
            ("groups_forbidden", 403, "Forbidden", RBAC_GROUPS_PATH, "read:rbac_groups"),
            # A Claude Console organization does not serve these routes at all.
            ("groups_absent", 404, "Not Found", f"{RBAC_GROUPS_PATH}/rbac_group_1/members", "read:rbac_groups"),
            ("roles_forbidden", 403, "Forbidden", RBAC_ROLES_PATH, "read:members"),
            ("roles_absent", 404, "Not Found", f"{RBAC_ROLES_PATH}/rbac_role_1/permissions", "read:members"),
            # A Claude Console organization answers 400 organization_type_not_supported.
            (
                "spend_limits_console_org",
                400,
                "Bad Request",
                f"{SPEND_LIMITS_PATH}/effective?limit=1000",
                "read:spend_limits",
            ),
            ("spend_limits_forbidden", 403, "Forbidden", f"{SPEND_LIMITS_PATH}?limit=1000", "read:spend_limits"),
            # Not under the spend limits path, so it needs entries of its own.
            (
                "increase_requests_console_org",
                400,
                "Bad Request",
                f"{SPEND_LIMIT_INCREASE_REQUESTS_PATH}?limit=1000",
                "read:spend_limits",
            ),
            (
                "increase_requests_forbidden",
                403,
                "Forbidden",
                f"{SPEND_LIMIT_INCREASE_REQUESTS_PATH}?limit=1000",
                "read:spend_limits",
            ),
            ("plugins_forbidden", 403, "Forbidden", f"{PLUGINS_PATH}?limit=100", "read:plugins"),
            ("marketplaces_absent", 404, "Not Found", f"{PLUGIN_MARKETPLACES_PATH}?limit=1000", "read:plugins"),
            # The analytics prefix also matches, and its message names the per-seat key, which these
            # reports do not need.
            ("usage_cost_forbidden", 403, "Forbidden", f"{ANALYTICS_COST_PATH}?limit=1000", "Admin API key or"),
            ("usage_forbidden", 403, "Forbidden", f"{ANALYTICS_USAGE_PATH}?limit=1000", "Admin API key or"),
        ]
    )
    def test_denial_names_the_scope_not_admin_access(
        self, _name: str, status: int, reason: str, path: str, expected_scope: str
    ) -> None:
        # The generic api.anthropic.com 403 also matches a group or role denial, and the first
        # matching entry supplies the message the customer reads. If it wins, the customer is told to
        # swap their key for a Console Admin API key when the real problem is a missing scope.
        errors = AnthropicSource().get_non_retryable_errors()
        observed = f"{status} Client Error: {reason} for url: https://api.anthropic.com{path}"
        matched = [message for pattern, message in errors.items() if error_message_matches(observed, [pattern])]
        assert matched, "a group or role denial must be non-retryable"
        assert expected_scope in (matched[0] or "")


_V1 = ANTHROPIC_VERSION_2023_06_01
_V2 = ANTHROPIC_VERSION_2026_10_21


class TestApiVersionDispatch:
    @parameterized.expand(
        [
            (
                "api_keys_legacy",
                "api_keys",
                _V1,
                [_entity_page([{"id": "k1", "workspace_id": "w1"}], has_more=False, last_id="k1")],
                {"workspace_id": "w1"},
                [],
            ),
            (
                "api_keys_workspace_scope",
                "api_keys",
                _V2,
                [
                    _entity_page(
                        [{"id": "k1", "scope": {"type": "workspace", "workspace_id": "w1"}}],
                        has_more=False,
                        last_id="k1",
                    )
                ],
                {"workspace_id": "w1"},
                ["scope"],
            ),
            (
                "api_keys_organization_scope",
                "api_keys",
                _V2,
                [_entity_page([{"id": "k1", "scope": {"type": "organization"}}], has_more=False, last_id="k1")],
                {"workspace_id": None},
                ["scope"],
            ),
            (
                "rbac_groups_legacy",
                "rbac_groups",
                _V1,
                [_token_page([{"id": "g1", "roles": ["r1"]}], has_more=False, next_page=None)],
                {"roles": ["r1"]},
                [],
            ),
            (
                "rbac_groups_renamed",
                "rbac_groups",
                _V2,
                [_token_page([{"id": "g1", "role_ids": ["r1"]}], has_more=False, next_page=None)],
                {"roles": ["r1"]},
                ["role_ids"],
            ),
            (
                "rbac_group_members_legacy",
                "rbac_group_members",
                _V1,
                [
                    _token_page([{"id": "g1"}], has_more=False, next_page=None),
                    _token_page([{"group_id": "g1", "user_id": "u1"}], has_more=False, next_page=None),
                ],
                {"group_id": "g1", "user_id": "u1"},
                [],
            ),
            (
                "rbac_group_members_renamed",
                "rbac_group_members",
                _V2,
                [
                    _token_page([{"id": "g1"}], has_more=False, next_page=None),
                    _token_page([{"rbac_group_id": "g1", "user_id": "u1"}], has_more=False, next_page=None),
                ],
                {"group_id": "g1", "user_id": "u1"},
                ["rbac_group_id"],
            ),
            (
                "rbac_roles_legacy",
                "rbac_roles",
                _V1,
                [_token_page([{"id": "r1", "name": "Admins"}], has_more=False, next_page=None)],
                {"name": "Admins"},
                [],
            ),
            (
                "rbac_roles_renamed",
                "rbac_roles",
                _V2,
                [_token_page([{"id": "r1", "display_name": "Admins"}], has_more=False, next_page=None)],
                {"name": "Admins"},
                ["display_name"],
            ),
            (
                "analytics_user_cost_legacy",
                "analytics_user_cost",
                _V1,
                [_report_page([_user_report_row()], has_more=False, next_page=None)],
                {"user_email": "dev@example.com"},
                [],
            ),
            (
                "analytics_user_cost_renamed",
                "analytics_user_cost",
                _V2,
                [
                    _report_page(
                        [{**_user_report_row(), "actor": {"user_id": "user_1", "email_address": "dev@example.com"}}],
                        has_more=False,
                        next_page=None,
                    )
                ],
                {"user_email": "dev@example.com"},
                [],
            ),
            (
                "analytics_summaries_legacy",
                "analytics_summaries",
                _V1,
                [ScriptedResponse(json={"summaries": [{"starting_at": "2026-03-04T00:00:00Z"}]})],
                {"starting_at": "2026-03-04T00:00:00Z"},
                [],
            ),
            (
                "analytics_summaries_renamed",
                "analytics_summaries",
                _V2,
                [ScriptedResponse(json={"data": [{"starting_at": "2026-03-04T00:00:00Z"}]})],
                {"starting_at": "2026-03-04T00:00:00Z"},
                [],
            ),
            (
                "backfilled_unversioned_pin_stays_legacy",
                "rbac_roles",
                "v1",
                [_token_page([{"id": "r1", "name": "Admins"}], has_more=False, next_page=None)],
                {"name": "Admins"},
                [],
            ),
            (
                "unpinned_follows_default",
                "rbac_roles",
                None,
                [_token_page([{"id": "r1", "display_name": "Admins"}], has_more=False, next_page=None)],
                {"name": "Admins"},
                ["display_name"],
            ),
        ]
    )
    def test_rows_keep_their_columns_under_each_version(
        self,
        _name: str,
        endpoint: str,
        api_version: str | None,
        script: list[ScriptedResponse],
        expected: dict[str, Any],
        absent: list[str],
    ) -> None:
        incremental: dict[str, Any] = {}
        incremental_fields = ANTHROPIC_ENDPOINTS[endpoint].incremental_fields
        if incremental_fields:
            incremental = {
                "incremental_field": incremental_fields[0]["field"],
                "db_incremental_field_last_value": _midnight(datetime.now(UTC).date()),
            }
        result = _driver().run(endpoint, script, api_version=api_version, **incremental)

        assert result.raised is None
        sent_version = {None: _V2, "v1": _V1}.get(api_version, api_version)
        assert {request.headers["anthropic-version"] for request in result.requests} == {sent_version}
        assert len(result.rows) == 1
        row = result.rows[0]
        assert {key: row.get(key) for key in expected} == expected
        assert [key for key in absent if key in row] == []
