import types
from datetime import UTC, date, datetime, timedelta

import pytest
import time_machine

from requests import HTTPError

from products.warehouse_sources.sources.checkly._config import ChecklySourceConfig
from products.warehouse_sources.sources.checkly.checkly import ChecklyResumeConfig, validate_credentials
from products.warehouse_sources.sources.checkly.source import ChecklySource
from products.warehouse_sources.sources.sdk import RESTClientRetryableError, ResumableSourceManager
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, scripted_network

CONFIG = ChecklySourceConfig(api_key="fake-checkly-key", account_id="00000000-0000-0000-0000-000000000001")
NOW = datetime(2026, 6, 1, tzinfo=UTC)
DRIVER = SourceDriver(ChecklySource(), CONFIG)


@pytest.mark.parametrize(
    "name,api_version,path",
    [
        ("checks", "v2", "/v2/checks"),
        ("checks", "v3", "/v3/checks"),
        ("check_groups", "v2", "/v1/check-groups"),
        ("check_groups", "v3", "/v1/check-groups"),
        ("alert_channels", "v2", "/v1/alert-channels"),
        ("alert_channels", "v3", "/v1/alert-channels"),
        ("error_groups", "v3", "/v1/error-groups"),
    ],
)
def test_list_pagination_auth_and_terminal_page(name: str, api_version: str, path: str) -> None:
    result = DRIVER.run(
        name,
        [ScriptedResponse(json=[{"id": "a"}]), ScriptedResponse(json=[{"id": "b"}]), ScriptedResponse(json=[])],
        api_version=api_version,
    )
    assert result.raised is None
    assert result.items == [[{"id": "a"}], [{"id": "b"}]]
    assert result.paths == [path] * 3
    assert result.params("limit") == ["100"] * 3
    assert result.params("page") == ["1", "2", "3"]
    for request in result.requests:
        assert request.headers["authorization"] == "Bearer fake-checkly-key"
        assert request.headers["x-checkly-account"] == CONFIG.account_id
    assert [state.paginator_state for state in result.saved_states] == [{"page": 2}, {"page": 3}]
    assert result.response is not None
    on_complete = result.response.on_complete
    # The completion hook is bound to the run's resume manager, so the test reaches it from there.
    assert isinstance(on_complete, types.MethodType)
    manager = on_complete.__self__
    assert isinstance(manager, ResumableSourceManager)
    with scripted_network([]):
        manager.save_state(result.saved_states[-1])
        manager.confirm()
        manager.commit()
        assert manager.load_state() == result.saved_states[-1]
        on_complete()
        assert manager.load_state() is None


@pytest.mark.parametrize(
    "name,api_version",
    [
        ("checks", "v2"),
        ("checks", "v3"),
        ("check_groups", "v2"),
        ("alert_channels", "v2"),
        ("private_locations", "v3"),
        ("error_groups", "v3"),
    ],
)
def test_definitions_project_only_safe_metadata(name: str, api_version: str) -> None:
    result = DRIVER.run(
        name,
        [
            ScriptedResponse(
                json=[
                    {
                        "id": "check-a",
                        "request": {
                            "url": "https://hooks.slack.com/services/T000/B000/SECRET",
                            "basicAuth": {"username": "user", "password": "secret"},
                            "body": "password=secret",
                            "headers": [{"key": "Authorization", "value": "Bearer secret"}],
                            "queryParameters": [{"key": "token", "value": "secret"}],
                            "grpcConfig": {"metadata": [{"key": "authorization", "value": "Bearer secret"}]},
                        },
                        "heartbeat": {"pingToken": "secret", "pingUrl": "https://checklyhq.com/ping/secret"},
                        "script": "login('secret')",
                        "localSetupScript": "setup('secret')",
                        "localTearDownScript": "teardown('secret')",
                        "apiCheckDefaults": {
                            "basicAuth": {"username": "user", "password": "group-secret"},
                            "environmentVariables": [{"key": "TOKEN", "value": "group-secret"}],
                            "headers": [{"key": "X-Api-Key", "value": "group-secret"}],
                            "browserCheckDefaults": {"script": "login('group-secret')"},
                        },
                        "config": {"webhookUrl": "https://example.com/secret"},
                        "newProviderField": "future-secret",
                        "requiredOutcomes": ["login succeeds"],
                        "constraints": [{"type": "REQUIRED_OUTCOME", "value": "login succeeds"}],
                        "keys": [{"id": "key-a", "rawKey": "pl_secret", "maskedKey": "...cret"}],
                        "proxyUrl": "https://user:secret@proxy.example.com:3128",
                        "rawErrorMessage": "GET https://example.com/?token=secret failed",
                        "rootCauseAnalyses": [{"analysis": "token=secret"}],
                    }
                ]
            ),
            *([] if name == "private_locations" else [ScriptedResponse(json=[])]),
        ],
        api_version=api_version,
    )
    assert result.raised is None
    assert result.items == [[{"id": "check-a"}]]


def test_statuses_are_unpaginated_and_exclude_null_statuses() -> None:
    result = DRIVER.run(
        "check_statuses",
        [ScriptedResponse(json=[None, {"checkId": "check-a", "hasFailures": False}])],
        api_version="v2",
    )
    assert result.raised is None
    assert result.items == [[{"checkId": "check-a", "hasFailures": False}]]
    assert result.paths == ["/v1/check-statuses"]
    assert result.queries == [{}]
    assert result.response is not None
    assert result.response.primary_keys == ["checkId"]


@time_machine.travel(NOW, tick=False)
@pytest.mark.parametrize(
    "incremental,watermark,expected_from",
    [
        (False, NOW - timedelta(hours=2), NOW - timedelta(days=30)),
        (True, None, NOW - timedelta(days=30)),
        (True, NOW - timedelta(hours=2), NOW - timedelta(hours=2)),
        (True, "2026-05-31T22:00:00Z", NOW - timedelta(hours=2)),
        (True, NOW - timedelta(days=90), NOW - timedelta(days=30)),
    ],
)
def test_result_fanout_cursor_and_time_filters(incremental: bool, watermark: object, expected_from: datetime) -> None:
    result = DRIVER.run(
        "check_results",
        [
            ScriptedResponse(json=[{"id": "check-a"}, {"id": "check-b"}]),
            ScriptedResponse(
                json={"entries": [{"id": "result-a", "created_at": "2026-05-31T23:00:00Z"}], "nextId": "cursor-a"}
            ),
            ScriptedResponse(json={"entries": [], "nextId": None}),
            ScriptedResponse(
                json={"entries": [{"id": "result-a", "created_at": "2026-05-31T22:00:00Z"}], "nextId": None}
            ),
            ScriptedResponse(json=[]),
        ],
        api_version="v2",
        incremental_field="created_at" if incremental else None,
        db_incremental_field_last_value=watermark,
    )
    assert result.raised is None
    assert [row["checkId"] for row in result.rows] == ["check-a", "check-b"]
    assert result.items[0][0]["created_at"] == NOW - timedelta(hours=1)
    assert result.response is not None
    assert result.response.primary_keys == ["checkId", "id"]
    assert result.response.sort_mode == "desc"
    assert result.paths == [
        "/v2/checks",
        "/v2/check-results/check-a",
        "/v2/check-results/check-a",
        "/v2/check-results/check-b",
        "/v2/checks",
    ]
    for request in result.requests[1:4]:
        assert request.param("from") == str(int(expected_from.timestamp()))
        assert request.param("to") == str(int(NOW.timestamp()))
        assert request.param("resultType") == "ALL"
        fields = (request.param("fields") or "").split(",")
        assert {"id", "checkId", "created_at", "responseTime", "hasFailures"} <= set(fields)
        assert "apiCheckResult" not in fields
        assert "browserCheckResult" not in fields
        assert request.param("checkId") is None
        assert request.param("page") is None
    assert result.params("nextId")[1:4] == [None, "cursor-a", None]
    states = result.saved_states
    assert states[0].paginator_state["child_state"] == {"cursor": "cursor-a"}
    assert states[-1].paginator_state["completed"] == ["/v2/check-results/check-a", "/v2/check-results/check-b"]
    assert all(state.to_timestamp == int(NOW.timestamp()) for state in states)


@time_machine.travel(NOW, tick=False)
@pytest.mark.parametrize("api_version", ["v2", "v3"])
def test_result_resume_preserves_window_and_skips_completed_checks(api_version: str) -> None:
    resume_state = ChecklyResumeConfig(
        paginator_state={
            "completed": ["/v2/check-results/check-a"],
            "current": "/v2/check-results/check-b",
            "child_state": {"cursor": "saved-cursor"},
        },
        from_timestamp=1700000000,
        to_timestamp=1700010000,
    )
    result = DRIVER.run(
        "check_results",
        [
            ScriptedResponse(json=[{"id": "check-a"}, {"id": "check-b"}]),
            ScriptedResponse(json={"entries": [{"id": "last"}], "nextId": None}),
            ScriptedResponse(json=[]),
        ],
        api_version=api_version,
        resume_state=resume_state,
    )
    assert result.raised is None
    assert result.items == [[{"id": "last", "checkId": "check-b"}]]
    assert result.paths == [f"/{api_version}/checks", "/v2/check-results/check-b", f"/{api_version}/checks"]
    assert result.requests[1].param("from") == "1700000000"
    assert result.requests[1].param("to") == "1700010000"
    assert result.requests[1].param("nextId") == "saved-cursor"


@time_machine.travel(NOW, tick=False)
@pytest.mark.parametrize("watermark", [NOW, NOW + timedelta(hours=1)])
def test_no_requests_for_future_or_empty_window(watermark: datetime) -> None:
    result = DRIVER.run(
        "check_results",
        [],
        incremental_field="created_at",
        db_incremental_field_last_value=watermark,
    )
    assert result.items == []
    assert result.requests == []
    assert result.raised is None


@pytest.mark.parametrize(
    "name,watermark,error",
    [("unknown", None, "Unknown Checkly table"), ("check_results", "bad", "timestamp is invalid")],
)
def test_rejects_invalid_pipeline_inputs(name: str, watermark: object, error: str) -> None:
    result = DRIVER.run(
        name,
        [],
        incremental_field="created_at",
        db_incremental_field_last_value=watermark,
    )
    assert isinstance(result.raised, ValueError)
    assert error in str(result.raised)
    assert result.requests == []


@pytest.mark.parametrize(
    "status,schema,valid,message,path",
    [
        (200, None, True, None, "/v2/checks"),
        (401, None, False, "rejected your API key", "/v2/checks"),
        (403, None, True, None, "/v2/checks"),
        (403, "checks", False, "key permissions", "/v2/checks"),
        (401, "check_results", False, "rejected your API key", "/v2/checks"),
        (200, "alert_channels", True, None, "/v1/alert-channels"),
        (200, "check_groups", True, None, "/v1/check-groups"),
        (200, "check_statuses", True, None, "/v1/check-statuses"),
        (200, "locations", True, None, "/v1/locations"),
        (200, "private_locations", True, None, "/v1/private-locations"),
        (200, "error_groups", True, None, "/v1/error-groups"),
        (200, "check_alerts", True, None, "/v1/check-alerts"),
        (200, "alert_notifications", True, None, "/v1/alert-notifications"),
        (200, "check_reports", True, None, "/v1/reporting"),
        (200, "status_pages", True, None, "/v3/status-pages"),
        (403, "status_page_incidents", False, "key permissions", "/v3/status-pages"),
        (200, "status_page_incident_updates", True, None, "/v3/status-pages"),
    ],
)
def test_credential_probe_and_auth_errors(
    status: int, schema: str | None, valid: bool, message: str | None, path: str
) -> None:
    with scripted_network(
        [ScriptedResponse(status=status, json=[] if status == 200 else {"statusCode": status, "error": "Unauthorized"})]
    ) as network:
        result, reason = validate_credentials(CONFIG, schema, "v2")
    assert result is valid
    assert reason is None if message is None else message in (reason or "")
    assert [request.path for request in network.requests_log] == [path]
    assert network.requests_log[0].query == (
        {} if schema in ("check_statuses", "locations", "private_locations", "check_reports") else {"limit": ("1",)}
    )
    assert network.requests_log[0].headers["authorization"] == "Bearer fake-checkly-key"
    if not valid:
        assert reason in ChecklySource().get_non_retryable_errors().values()


@pytest.mark.parametrize("status", [401, 403, 404])
def test_sync_http_errors_are_terminal(status: int) -> None:
    result = DRIVER.run(
        "checks", [ScriptedResponse(status=status, json={"statusCode": status, "error": "Unauthorized"})]
    )
    assert isinstance(result.raised, HTTPError)
    assert len(result.requests) == 1
    matches = [value for key, value in ChecklySource().get_non_retryable_errors().items() if key in str(result.raised)]
    assert len(matches) == (0 if status == 404 else 1)


@pytest.mark.parametrize("status", [429, 500])
def test_transient_errors_use_framework_retries(status: int) -> None:
    result = DRIVER.run("checks", [ScriptedResponse(status=status, json={"statusCode": status})] * 5)
    assert isinstance(result.raised, RESTClientRetryableError)
    assert len(result.requests) == 5


@pytest.mark.parametrize("api_version,path", [(None, "/v3/checks"), ("v2", "/v2/checks"), ("v3", "/v3/checks")])
def test_source_probe_uses_pinned_or_default_version(api_version: str | None, path: str) -> None:
    with scripted_network([ScriptedResponse(json=[])]) as network:
        assert ChecklySource().validate_credentials(CONFIG, team_id=1, api_version=api_version) == (True, None)
    assert [request.path for request in network.requests_log] == [path]


def test_unknown_schema_probe_makes_no_request() -> None:
    with scripted_network([]) as network:
        assert validate_credentials(CONFIG, "unknown", "v2") == (False, "Unknown Checkly table: unknown")
    assert network.requests_log == []


def test_credential_probe_preserves_unexpected_errors() -> None:
    with scripted_network([ScriptedResponse(status=404, json={"statusCode": 404})]):
        with pytest.raises(HTTPError):
            validate_credentials(CONFIG, None, "v2")


def test_unsupported_version_makes_no_request() -> None:
    result = DRIVER.run("checks", [], api_version="v1")
    assert isinstance(result.raised, ValueError)
    assert "API version is not supported" in str(result.raised)
    assert result.requests == []


def _ts(value: datetime) -> str:
    return str(int(value.timestamp()))


@time_machine.travel(NOW, tick=False)
@pytest.mark.parametrize(
    "name,window,secret_row,timestamp_field",
    [
        (
            "check_alerts",
            timedelta(hours=6),
            {"id": "alert-a", "checkId": "check-a", "created_at": "2026-05-31T17:00:00Z", "error": "token=secret"},
            "created_at",
        ),
        (
            "alert_notifications",
            timedelta(hours=24),
            {
                "id": "notification-a",
                "status": "FAILURE",
                "timestamp": "2026-05-31T17:00:00Z",
                "alertConfig": {"url": "https://hooks.slack.com/services/T000/B000/SECRET"},
                "notificationResult": "token=secret",
            },
            "timestamp",
        ),
    ],
)
def test_windowed_events_walk_bounded_windows_and_stage_the_next_window(
    name: str, window: timedelta, secret_row: dict, timestamp_field: str
) -> None:
    start = NOW - window - timedelta(hours=2)
    result = DRIVER.run(
        name,
        [ScriptedResponse(json=[secret_row]), ScriptedResponse(json=[]), ScriptedResponse(json=[])],
        incremental_field=timestamp_field,
        db_incremental_field_last_value=start,
    )
    assert result.raised is None
    assert [set(row) for row in result.rows] == [set(secret_row) - {"error", "alertConfig", "notificationResult"}]
    assert result.rows[0][timestamp_field] == datetime(2026, 5, 31, 17, tzinfo=UTC)
    assert result.params("from") == [_ts(start), _ts(start), _ts(start + window)]
    assert result.params("to") == [_ts(start + window), _ts(start + window), _ts(NOW)]
    assert result.params("page") == ["1", "2", "1"]
    assert [(state.window_start, state.paginator_state) for state in result.saved_states] == [
        (int((start).timestamp()), {"page": 2}),
        (int((start + window).timestamp()), {}),
    ]
    assert result.completed_state is None
    assert result.response is not None
    assert result.response.sort_mode is None


@time_machine.travel(NOW, tick=False)
@pytest.mark.parametrize(
    "incremental,watermark,expected_from",
    [
        (False, NOW - timedelta(hours=2), NOW - timedelta(days=30)),
        (True, None, NOW - timedelta(days=30)),
        (True, NOW - timedelta(days=90), NOW - timedelta(days=30)),
        (True, NOW - timedelta(days=29, hours=1), NOW - timedelta(days=29, hours=1)),
    ],
)
def test_windowed_events_start_from_watermark_within_history(
    incremental: bool, watermark: datetime | None, expected_from: datetime
) -> None:
    result = DRIVER.run(
        "alert_notifications",
        [ScriptedResponse(json=[])] * 31,
        incremental_field="timestamp" if incremental else None,
        db_incremental_field_last_value=watermark,
    )
    assert result.raised is None
    assert result.requests[0].param("from") == _ts(expected_from)
    assert result.requests[-1].param("to") == _ts(NOW)
    for request in result.requests:
        assert int(request.param("to") or 0) - int(request.param("from") or 0) <= 24 * 60 * 60


@time_machine.travel(NOW, tick=False)
def test_windowed_events_resume_at_saved_window_and_page() -> None:
    window_start = int((NOW - timedelta(hours=9)).timestamp())
    resume_state = ChecklyResumeConfig(
        paginator_state={"page": 3},
        from_timestamp=window_start - 6 * 60 * 60,
        to_timestamp=int((NOW - timedelta(hours=1)).timestamp()),
        window_start=window_start,
    )
    result = DRIVER.run(
        "check_alerts",
        [ScriptedResponse(json=[]), ScriptedResponse(json=[])],
        incremental_field="created_at",
        db_incremental_field_last_value=NOW - timedelta(days=2),
        resume_state=resume_state,
    )
    assert result.raised is None
    assert result.params("from") == [str(window_start), str(window_start + 6 * 60 * 60)]
    assert result.params("to") == [str(window_start + 6 * 60 * 60), _ts(NOW - timedelta(hours=1))]
    assert result.params("page") == ["3", "1"]


REPORT_NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)


@time_machine.travel(REPORT_NOW, tick=False)
@pytest.mark.parametrize(
    "incremental,watermark,expected_from",
    [
        (False, None, datetime(2026, 3, 3, tzinfo=UTC)),
        (True, None, datetime(2026, 3, 3, tzinfo=UTC)),
        (True, "2026-05-30T00:00:00.000Z", datetime(2026, 5, 30, tzinfo=UTC)),
        (True, datetime(2026, 5, 30, 5, tzinfo=UTC), datetime(2026, 5, 30, tzinfo=UTC)),
        (True, datetime(2025, 1, 1, tzinfo=UTC), datetime(2026, 3, 3, tzinfo=UTC)),
        (True, datetime(2026, 7, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC)),
    ],
)
def test_check_reports_split_daily_buckets_into_rows(
    incremental: bool, watermark: object, expected_from: datetime
) -> None:
    result = DRIVER.run(
        "check_reports",
        [
            ScriptedResponse(
                json=[
                    {
                        "checkId": "check-a",
                        "name": "API check",
                        "checkType": "API",
                        "deactivated": False,
                        "tags": ["production"],
                        "aggregates": [
                            {
                                "from": "2026-05-31T00:00:00.000Z",
                                "to": "2026-06-01T00:00:00.000Z",
                                "successRatio": 99.5,
                                "avg": 120,
                                "p95": 300,
                                "p99": 450,
                            },
                            {
                                "from": "2026-06-01T00:00:00.000Z",
                                "to": "2026-06-01T12:00:00.000Z",
                                "successRatio": 100,
                                "avg": 110,
                                "p95": 280,
                                "p99": 400,
                            },
                        ],
                    },
                    {"checkId": "check-b", "name": "Idle check", "checkType": "API", "deactivated": True, "tags": []},
                ]
            )
        ],
        incremental_field="bucketStart" if incremental else None,
        db_incremental_field_last_value=watermark,
    )
    assert result.raised is None
    assert result.paths == ["/v1/reporting"]
    assert result.queries == [
        {"from": (_ts(expected_from),), "to": (_ts(REPORT_NOW),), "granularity": ("day",)},
    ]
    assert [(row["checkId"], row["bucketStart"], row["bucketEnd"], row["successRatio"]) for row in result.rows] == [
        ("check-a", datetime(2026, 5, 31, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC), 99.5),
        ("check-a", datetime(2026, 6, 1, tzinfo=UTC), datetime(2026, 6, 1, 12, tzinfo=UTC), 100),
    ]
    assert result.rows[0]["tags"] == ["production"]
    assert result.response is not None
    assert result.response.primary_keys == ["checkId", "bucketStart"]


def test_status_page_incidents_follow_cursors_for_each_page() -> None:
    result = DRIVER.run(
        "status_page_incidents",
        [
            ScriptedResponse(json={"length": 1, "entries": [{"id": "page-a"}], "nextId": "pages-2"}),
            ScriptedResponse(
                json={"length": 1, "entries": [{"id": "inc-a", "statusPageId": "page-a"}], "nextId": "inc-2"}
            ),
            ScriptedResponse(
                json={"length": 1, "entries": [{"id": "inc-b", "statusPageId": "page-a"}], "nextId": None}
            ),
            ScriptedResponse(json={"length": 1, "entries": [{"id": "page-b"}], "nextId": None}),
            ScriptedResponse(json={"length": 0, "entries": [], "nextId": None}),
        ],
    )
    assert result.raised is None
    assert [(row["statusPageId"], row["id"]) for row in result.rows] == [("page-a", "inc-a"), ("page-a", "inc-b")]
    assert result.paths == [
        "/v3/status-pages",
        "/v3/status-pages/page-a/incidents",
        "/v3/status-pages/page-a/incidents",
        "/v3/status-pages",
        "/v3/status-pages/page-b/incidents",
    ]
    assert result.params("nextId") == [None, None, "inc-2", "pages-2", None]
    assert result.response is not None
    assert result.response.primary_keys == ["statusPageId", "id"]


def test_status_page_incident_updates_carry_their_incident_id() -> None:
    result = DRIVER.run(
        "status_page_incident_updates",
        [
            ScriptedResponse(json={"length": 1, "entries": [{"id": "page-a"}], "nextId": None}),
            ScriptedResponse(
                json={
                    "length": 2,
                    "entries": [
                        {"id": "inc-a", "statusPageId": "page-a"},
                        {"id": "inc-b", "statusPageId": "page-a"},
                    ],
                    "nextId": None,
                }
            ),
            ScriptedResponse(json=[{"id": "update-1", "status": "INVESTIGATING"}]),
            ScriptedResponse(json=[{"id": "update-2", "status": "RESOLVED"}]),
        ],
    )
    assert result.raised is None
    assert [(row["incidentId"], row["id"]) for row in result.rows] == [("inc-a", "update-1"), ("inc-b", "update-2")]
    assert result.paths == [
        "/v3/status-pages",
        "/v3/status-pages/page-a/incidents",
        "/v3/status-pages/page-a/incidents/inc-a/incident-updates",
        "/v3/status-pages/page-a/incidents/inc-b/incident-updates",
    ]
    assert result.response is not None
    assert result.response.primary_keys == ["incidentId", "id"]


@time_machine.travel(NOW, tick=False)
@pytest.mark.parametrize(
    "incremental,watermark,expected_from",
    [
        (False, NOW - timedelta(hours=2), None),
        (True, None, None),
        (True, "2026-05-31T22:00:00Z", str(int((NOW - timedelta(hours=2)).timestamp()))),
        (True, NOW - timedelta(days=3), str(int((NOW - timedelta(days=3)).timestamp()))),
    ],
)
def test_test_sessions_follow_cursor_with_creation_filter(
    incremental: bool, watermark: object, expected_from: str | None
) -> None:
    session = {
        "id": "session-a",
        "status": "PASSED",
        "branchName": "main",
        "repoUrl": "https://user:secret@github.example.com/acme/app.git",
        "created_at": "2026-05-31T23:00:00Z",
        "stoppedAt": None,
        "futureField": "secret",
    }
    result = DRIVER.run(
        "test_sessions",
        [
            ScriptedResponse(json={"length": 1, "entries": [session], "nextId": "cursor-a"}),
            ScriptedResponse(json={"length": 1, "entries": [{"id": "session-b"}], "nextId": None}),
        ],
        incremental_field="created_at" if incremental else None,
        db_incremental_field_last_value=watermark,
    )
    assert result.raised is None
    assert result.rows == [
        {
            "id": "session-a",
            "status": "PASSED",
            "branchName": "main",
            "created_at": NOW - timedelta(hours=1),
            "stoppedAt": None,
        },
        {"id": "session-b"},
    ]
    assert result.paths == ["/v1/test-sessions"] * 2
    assert result.params("nextId") == [None, "cursor-a"]
    assert result.params("from") == [expected_from] * 2
    assert result.params("to") == [str(int(NOW.timestamp()))] * 2
    assert [state.paginator_state for state in result.saved_states] == [{"cursor": "cursor-a"}]
    assert result.response is not None
    assert result.response.sort_mode is None


@time_machine.travel(NOW, tick=False)
def test_test_sessions_resume_keeps_the_saved_window() -> None:
    result = DRIVER.run(
        "test_sessions",
        [ScriptedResponse(json={"length": 1, "entries": [{"id": "session-b"}], "nextId": None})],
        incremental_field="created_at",
        db_incremental_field_last_value=NOW - timedelta(hours=2),
        resume_state=ChecklyResumeConfig(
            paginator_state={"cursor": "saved-cursor"}, from_timestamp=1700000000, to_timestamp=1700010000
        ),
    )
    assert result.raised is None
    assert result.rows == [{"id": "session-b"}]
    assert result.queries[0]["nextId"] == ("saved-cursor",)
    assert result.queries[0]["from"] == ("1700000000",)
    assert result.queries[0]["to"] == ("1700010000",)


@time_machine.travel(NOW, tick=False)
@pytest.mark.parametrize(
    "incremental,watermark,expected_from",
    [
        (False, None, None),
        (True, None, None),
        (True, date(2026, 5, 29), "2026-05-29"),
        (True, "2026-05-29", "2026-05-29"),
    ],
)
def test_usage_series_rows_carry_dimensions_unit_and_runs(
    incremental: bool, watermark: object, expected_from: str | None
) -> None:
    result = DRIVER.run(
        "usage_series",
        [
            ScriptedResponse(
                json={
                    "unit": "credits",
                    "data": [
                        {
                            "periodStart": "2026-05-30",
                            "periodEnd": "2026-05-30",
                            "dimensions": {
                                "accountId": "account-a",
                                "usageTermsId": "terms-a",
                                "pricingRuleKey": "apiChecks",
                                "checkType": None,
                            },
                            "creditsUsed": 1.5,
                            "unitsUsed": 1.5,
                            "contributions": [{"pricingRule": {"method": "per_unit"}}],
                            "monitorDays": None,
                            "runs": {"totalRuns": 10, "failedRuns": 2},
                        }
                    ],
                    "nextId": "cursor-a",
                }
            ),
            ScriptedResponse(json={"unit": "credits", "data": [], "nextId": "cursor-b"}),
            ScriptedResponse(
                json={
                    "unit": "usdCents",
                    "data": [{"periodStart": "2026-05-31", "periodEnd": "2026-05-31", "dimensions": {}, "runs": None}],
                    "nextId": None,
                }
            ),
        ],
        incremental_field="periodStart" if incremental else None,
        db_incremental_field_last_value=watermark,
    )
    assert result.raised is None
    first, second = result.rows
    assert first == {
        "periodStart": date(2026, 5, 30),
        "periodEnd": date(2026, 5, 30),
        "accountId": "account-a",
        "usageTermsId": "terms-a",
        "pricingRuleKey": "apiChecks",
        "checkType": None,
        "unit": "credits",
        "unitsUsed": 1.5,
        "monitorDays": None,
        "totalRuns": 10,
        "finalRuns": None,
        "retryRuns": None,
        "cancelledRuns": None,
        "degradedRuns": None,
        "failedRuns": 2,
        "errorRuns": None,
        "abortedRuns": None,
        "overMaxResponseTimeRuns": None,
    }
    assert (second["periodStart"], second["unit"], second["totalRuns"]) == (date(2026, 5, 31), "usdCents", None)
    assert result.paths == ["/v2/usage/series"] * 3
    assert result.params("nextId") == [None, "cursor-a", "cursor-b"]
    for query in result.queries:
        assert query.get("from") == (None if expected_from is None else (expected_from,))
        assert query["to"] == ("2026-06-01",)
        assert query["interval"] == ("day",)
        assert query["groupBy"] == ("account", "usageTerm", "pricingRule", "checkType")
        assert query["include"] == ("runs", "monitorDays")
    assert [state.paginator_state for state in result.saved_states] == [{"cursor": "cursor-a"}, {"cursor": "cursor-b"}]
    assert result.response is not None
    assert result.response.primary_keys == ["periodStart", "accountId", "usageTermsId", "pricingRuleKey", "checkType"]


@time_machine.travel(NOW, tick=False)
def test_usage_series_resume_keeps_the_saved_query() -> None:
    result = DRIVER.run(
        "usage_series",
        [ScriptedResponse(json={"unit": "credits", "data": [], "nextId": None})],
        incremental_field="periodStart",
        db_incremental_field_last_value=date(2026, 5, 31),
        resume_state=ChecklyResumeConfig(
            paginator_state={"cursor": "saved-cursor"},
            from_timestamp=int(datetime(2026, 5, 1, tzinfo=UTC).timestamp()),
            to_timestamp=int(datetime(2026, 5, 20, tzinfo=UTC).timestamp()),
        ),
    )
    assert result.raised is None
    assert result.queries == [
        {
            "nextId": ("saved-cursor",),
            "from": ("2026-05-01",),
            "to": ("2026-05-20",),
            "interval": ("day",),
            "groupBy": ("account", "usageTerm", "pricingRule", "checkType"),
            "include": ("runs", "monitorDays"),
            "limit": ("500",),
        }
    ]
