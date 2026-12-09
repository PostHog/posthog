from datetime import UTC, datetime
from typing import Any

import pytest
import time_machine

from parameterized import parameterized

from products.warehouse_sources.sources.railway import railway
from products.warehouse_sources.sources.railway._config import RailwaySourceConfig
from products.warehouse_sources.sources.railway.railway import (
    RailwayResumeConfig,
    RailwayRetryableError,
    validate_credentials,
)
from products.warehouse_sources.sources.railway.source import RailwaySource
from products.warehouse_sources.sources.sdk.testing import (
    DriveResult,
    ScriptedResponse,
    SourceDriver,
    always,
    scripted_network,
)


def _connection(path: tuple[str, ...], nodes: list[dict[str, Any]], end_cursor: str | None = None) -> dict[str, Any]:
    data: Any = {
        "edges": [{"node": node} for node in nodes],
        "pageInfo": {"hasNextPage": end_cursor is not None, "endCursor": end_cursor},
    }
    for key in reversed(path):
        data = {key: data}
    return {"data": data}


def _projects_page(ids: list[str], end_cursor: str | None = None) -> dict[str, Any]:
    return _connection(("projects",), [{"id": project_id} for project_id in ids], end_cursor)


_NOT_FOUND: dict[str, Any] = {"errors": [{"message": "Not Found"}], "data": None}


def _usage_page(usage: list[dict[str, Any]], end_cursor: str | None = None) -> dict[str, Any]:
    return {
        "data": {
            "projectServiceUsage": {
                "usage": usage,
                "pageInfo": {"hasNextPage": end_cursor is not None, "endCursor": end_cursor},
            }
        }
    }


def _run(endpoint: str, responses: list[dict[str, Any]], **inputs: Any) -> DriveResult:
    script: list[ScriptedResponse | BaseException] = [ScriptedResponse(json=payload) for payload in responses]
    return SourceDriver(RailwaySource(), RailwaySourceConfig(api_token="token")).run(endpoint, script, **inputs)


def _request_variables(result: DriveResult, call_index: int) -> dict[str, Any]:
    return result.requests[call_index].json()["variables"]


def _batch_ids(result: DriveResult) -> list[list[str]]:
    return [[row["id"] for row in batch] for batch in result.items]


class TestRailway:
    def test_projects_pagination_follows_cursor_and_saves_state_after_yield(self):
        result = _run(
            "projects",
            [
                _projects_page(["p1", "p2"], end_cursor="c1"),
                _projects_page(["p3"]),
            ],
        )

        assert _batch_ids(result) == [["p1", "p2"], ["p3"]]
        assert _request_variables(result, 0)["after"] is None
        assert _request_variables(result, 1)["after"] == "c1"
        # State saved once (after the first page yielded) — never for the terminal page.
        assert [state.cursor for state in result.saved_states] == ["c1"]

    def test_projects_resume_starts_from_saved_cursor(self):
        result = _run("projects", [_projects_page(["p3"])], resume_state=RailwayResumeConfig(cursor="c9"))

        assert _request_variables(result, 0)["after"] == "c9"

    def test_a_run_with_no_saved_state_starts_from_the_first_page(self):
        result = _run("projects", [_projects_page(["p3"])])

        assert _request_variables(result, 0)["after"] is None

    def test_fan_out_resume_skips_completed_projects_and_uses_saved_cursor(self):
        result = _run(
            "services",
            [
                _projects_page(["p1", "p2", "p3"]),
                _connection(("project", "services"), [{"id": "s2b", "projectId": "p2"}]),
                _connection(("project", "services"), [{"id": "s3", "projectId": "p3"}]),
            ],
            resume_state=RailwayResumeConfig(cursor="c5", project_id="p2"),
        )

        first_child = _request_variables(result, 1)
        assert first_child["projectId"] == "p2"
        assert first_child["after"] == "c5"
        # p3 starts fresh — the saved cursor belongs to p2's connection only.
        assert _request_variables(result, 2)["after"] is None

    def test_fan_out_skips_project_deleted_mid_sync(self):
        result = _run(
            "services",
            [
                _projects_page(["p1", "p2"]),
                {"data": {"project": None}},
                _connection(("project", "services"), [{"id": "s2", "projectId": "p2"}]),
            ],
        )

        assert _batch_ids(result) == [["s2"]]

    def test_project_members_rows_carry_project_id(self):
        result = _run(
            "project_members",
            [
                _projects_page(["p1"]),
                {"data": {"projectMembers": [{"id": "u1", "email": "a@b.c", "role": "ADMIN"}]}},
            ],
        )

        assert result.items == [[{"project_id": "p1", "id": "u1", "email": "a@b.c", "role": "ADMIN"}]]

    def test_deployments_incremental_stops_once_page_predates_watermark(self):
        deployments_path = ("deployments",)
        result = _run(
            "deployments",
            [
                _projects_page(["p1"]),
                _connection(
                    deployments_path,
                    [
                        {"id": "d1", "createdAt": "2024-07-01T00:00:00Z"},
                        {"id": "d2", "createdAt": "2024-06-15T00:00:00Z"},
                    ],
                    end_cursor="c1",
                ),
                _connection(
                    deployments_path,
                    [
                        {"id": "d3", "createdAt": "2024-05-01T00:00:00Z"},
                        {"id": "d4", "createdAt": "2024-04-01T00:00:00Z"},
                    ],
                    end_cursor="c2",
                ),
                # A third page exists server-side but must never be requested.
            ],
            incremental_field="createdAt",
            db_incremental_field_last_value=datetime(2024, 6, 1, tzinfo=UTC),
        )

        # Both pages yielded (the boundary page merges/dedupes), but pagination stops there.
        assert result.raised is None
        assert _batch_ids(result) == [["d1", "d2"], ["d3", "d4"]]
        assert len(result.requests) == 3

    def test_deployment_events_carry_deployment_context_and_skip_deployments_before_watermark(self):
        result = _run(
            "deployment_events",
            [
                _projects_page(["p1"]),
                _connection(
                    ("deployments",),
                    [
                        {"id": "d1", "serviceId": "s1", "environmentId": "e1", "createdAt": "2024-07-01T00:00:00Z"},
                    ],
                    end_cursor="c1",
                ),
                _connection(
                    ("deploymentEvents",),
                    [{"id": "ev1", "step": "BUILD_IMAGE", "createdAt": "2024-07-01T00:01:00Z"}],
                ),
                _connection(("deployments",), [{"id": "d2", "createdAt": "2024-05-01T00:00:00Z"}], end_cursor="c2"),
                # d2 predates the watermark: no events request for it, and the page after it is never
                # requested.
            ],
            incremental_field="createdAt",
            db_incremental_field_last_value=datetime(2024, 6, 1, tzinfo=UTC),
        )

        assert result.raised is None
        assert result.items == [
            [
                {
                    "deployment_id": "d1",
                    "project_id": "p1",
                    "service_id": "s1",
                    "environment_id": "e1",
                    "id": "ev1",
                    "step": "BUILD_IMAGE",
                    "createdAt": "2024-07-01T00:01:00Z",
                }
            ]
        ]
        assert len(result.requests) == 4
        assert _request_variables(result, 2)["deploymentId"] == "d1"

    def test_deployment_events_resume_at_the_saved_deployment_and_stage_the_next_position(self):
        result = _run(
            "deployment_events",
            [
                _projects_page(["p1", "p2"]),
                _connection(("deployments",), [{"id": "d1"}, {"id": "d2"}, {"id": "d3"}]),
                _connection(("deploymentEvents",), [{"id": "ev2"}]),
                _connection(("deploymentEvents",), [{"id": "ev3"}]),
            ],
            resume_state=RailwayResumeConfig(cursor="c4", project_id="p2", parent_id="d2", child_cursor="e1"),
        )

        assert _request_variables(result, 1) == {"projectId": "p2", "first": 100, "after": "c4"}
        assert _request_variables(result, 2) == {"deploymentId": "d2", "first": 100, "after": "e1"}
        assert _request_variables(result, 3)["after"] is None
        assert _batch_ids(result) == [["ev2"], ["ev3"]]
        # The state staged before each batch points past it, so a resumed full refresh appends no
        # batch twice. The last batch keeps the earlier position rather than restarting the walk.
        assert [(state.cursor, state.project_id, state.parent_id) for state in result.saved_states] == [
            ("c4", "p2", "d3")
        ]

    def test_deployment_events_resume_pages_forward_to_a_saved_deployment_pushed_off_the_first_page(self):
        result = _run(
            "deployment_events",
            [
                _projects_page(["p1"]),
                # New deployments now fill the first page, and d1 and d2 were already read.
                _connection(("deployments",), [{"id": "d9"}, {"id": "d1"}, {"id": "d2"}], end_cursor="c1"),
                _connection(("deployments",), [{"id": "d3"}]),
                _connection(("deploymentEvents",), [{"id": "ev3"}]),
            ],
            resume_state=RailwayResumeConfig(project_id="p1", parent_id="d3"),
        )

        assert result.raised is None
        assert _request_variables(result, 2)["after"] == "c1"
        assert _request_variables(result, 3)["deploymentId"] == "d3"
        assert _batch_ids(result) == [["ev3"]]
        assert len(result.requests) == 4

    def test_service_instances_resume_at_the_saved_environment_and_stage_the_next_position(self):
        result = _run(
            "service_instances",
            [
                _projects_page(["p1", "p2"]),
                _connection(("environments",), [{"id": "e1"}, {"id": "e2"}]),
                _connection(("environment", "serviceInstances"), [{"id": "si2", "serviceId": "s1"}], end_cursor="c4"),
                _connection(("environment", "serviceInstances"), [{"id": "si3"}]),
                _connection(("environments",), [{"id": "e3"}]),
                _connection(("environment", "serviceInstances"), []),
            ],
            resume_state=RailwayResumeConfig(project_id="p1", parent_id="e2", cursor="c3"),
        )

        assert result.raised is None
        assert _request_variables(result, 2) == {"environmentId": "e2", "first": 100, "after": "c3"}
        assert _request_variables(result, 3)["after"] == "c4"
        assert _request_variables(result, 5) == {"environmentId": "e3", "first": 100, "after": None}
        assert result.items == [
            [{"project_id": "p1", "id": "si2", "serviceId": "s1"}],
            [{"project_id": "p1", "id": "si3"}],
        ]
        # The last batch stages a completed position, so a retry after it is written reads nothing.
        assert [
            (state.project_id, state.parent_id, state.cursor, state.completed) for state in result.saved_states
        ] == [
            ("p1", "e2", "c4", False),
            ("p2", None, None, False),
            (None, None, None, True),
        ]

    @parameterized.expand(
        [
            ("completed_run", RailwayResumeConfig(completed=True), [], []),
            (
                "deleted_environment",
                RailwayResumeConfig(
                    project_id="p1", project_index=0, parent_id="e-deleted", parent_index=1, cursor="c3"
                ),
                [_projects_page(["p1"]), _connection(("environments",), [{"id": "e1"}, {"id": "e2"}])],
                [("e2", None)],
            ),
            (
                "deleted_project",
                RailwayResumeConfig(project_id="p-deleted", project_index=1, parent_id="e2", parent_index=1),
                [_projects_page(["p1", "p3"]), _connection(("environments",), [{"id": "e3"}, {"id": "e4"}])],
                [("e3", None), ("e4", None)],
            ),
        ]
    )
    def test_environment_walk_retry_reads_no_completed_environment(
        self, _name, resume_state, responses, expected_reads
    ):
        result = _run(
            "service_instances",
            [*responses, *[_connection(("environment", "serviceInstances"), [])] * len(expected_reads)],
            resume_state=resume_state,
        )

        assert result.raised is None
        reads = [
            (variables["environmentId"], variables["after"])
            for variables in (_request_variables(result, index) for index in range(len(result.requests)))
            if "environmentId" in variables
        ]
        assert reads == expected_reads

    @parameterized.expand([("saved_instance", "vi2", None), ("deleted_instance", "vi-deleted", 1)])
    def test_volume_instance_backups_resume_at_the_saved_volume_instance(self, _name, child_id, child_index):
        result = _run(
            "volume_instance_backups",
            [
                _projects_page(["p1"]),
                _connection(("environments",), [{"id": "e1"}]),
                _connection(
                    ("environment", "volumeInstances"),
                    [{"id": "vi1"}, {"id": "vi2", "volumeId": "v2", "serviceId": "s2"}, {"id": "vi3"}],
                ),
                {"data": {"volumeInstanceBackupList": [{"id": "b1"}]}},
                {"data": {"volumeInstanceBackupList": []}},
            ],
            resume_state=RailwayResumeConfig(
                project_id="p1", parent_id="e1", child_id=child_id, child_index=child_index
            ),
        )

        assert result.raised is None
        assert [_request_variables(result, index) for index in (3, 4)] == [
            {"volumeInstanceId": "vi2"},
            {"volumeInstanceId": "vi3"},
        ]
        assert result.items == [
            [
                {
                    "project_id": "p1",
                    "environment_id": "e1",
                    "volume_instance_id": "vi2",
                    "volume_id": "v2",
                    "service_id": "s2",
                    "id": "b1",
                }
            ]
        ]
        assert [(state.child_id, state.child_index, state.completed) for state in result.saved_states] == [
            ("vi3", 2, False),
            (None, None, True),
        ]

    @parameterized.expand(
        [
            (
                "environment",
                "service_instances",
                [
                    _projects_page(["p1"]),
                    _connection(("environments",), [{"id": "e1"}, {"id": "e2"}, {"id": "e3"}]),
                    _connection(("environment", "serviceInstances"), [{"id": "si1"}]),
                    _NOT_FOUND,
                    _connection(("environment", "serviceInstances"), [{"id": "si3"}]),
                ],
                [["si1"], ["si3"]],
                [("e2", False), ("e3", False), (None, True)],
            ),
            (
                "last_environment",
                "service_instances",
                [
                    _projects_page(["p1"]),
                    _connection(("environments",), [{"id": "e1"}, {"id": "e2"}]),
                    _connection(("environment", "serviceInstances"), [{"id": "si1"}]),
                    _NOT_FOUND,
                ],
                [["si1"]],
                [("e2", False), (None, True)],
            ),
            (
                "volume_instance",
                "volume_instance_backups",
                [
                    _projects_page(["p1"]),
                    _connection(("environments",), [{"id": "e1"}]),
                    _connection(("environment", "volumeInstances"), [{"id": "vi1"}, {"id": "vi2"}]),
                    _NOT_FOUND,
                    {"data": {"volumeInstanceBackupList": [{"id": "b2"}]}},
                ],
                [["b2"]],
                [("e1", False), (None, True)],
            ),
        ]
    )
    def test_environment_walk_skips_a_parent_railway_cannot_find(
        self, _name, endpoint, responses, expected_batches, expected_states
    ):
        result = _run(endpoint, responses)

        assert result.raised is None
        assert len(result.requests) == len(responses)
        assert _batch_ids(result) == expected_batches
        assert [(state.parent_id, state.completed) for state in result.saved_states] == expected_states

    def test_not_found_on_the_project_listing_still_fails_the_sync(self):
        result = _run("service_instances", [_NOT_FOUND])

        assert result.raised is not None
        assert "Not Found" in str(result.raised)

    @time_machine.travel("2024-07-03T12:00:00Z", tick=False)
    def test_usage_reads_one_day_window_per_workspace_from_the_watermark_day(self):
        result = _run(
            "usage",
            [
                _connection(
                    ("projects",),
                    [{"id": "p1", "workspaceId": "w1"}, {"id": "p2", "workspaceId": "w1"}],
                ),
                _usage_page(
                    [{"measurement": "CPU_USAGE", "value": 1.5, "tags": {"projectId": "p1", "serviceId": None}}],
                    end_cursor="p1",
                ),
                _usage_page([{"measurement": "CPU_USAGE", "value": 2.0, "tags": {"projectId": "p2"}}]),
                _usage_page([]),
            ],
            incremental_field="date",
            db_incremental_field_last_value=datetime(2024, 7, 2, 0, 0, tzinfo=UTC),
        )

        assert result.raised is None
        windows = [
            (variables["workspaceId"], variables["startDate"], variables["endDate"], variables["after"])
            for variables in (_request_variables(result, index) for index in range(1, len(result.requests)))
        ]
        assert windows == [
            ("w1", "2024-07-02T00:00:00+00:00", "2024-07-03T00:00:00+00:00", None),
            ("w1", "2024-07-02T00:00:00+00:00", "2024-07-03T00:00:00+00:00", "p1"),
            ("w1", "2024-07-03T00:00:00+00:00", "2024-07-03T12:00:00+00:00", None),
        ]
        # Null tags must still give a non-null, stable key, or merges seed duplicate rows.
        assert _batch_ids(result) == [["2024-07-02:p1:::CPU_USAGE"], ["2024-07-02:p2:::CPU_USAGE"]]
        assert result.items[0][0]["date"] == datetime(2024, 7, 2, tzinfo=UTC)
        assert [(state.window_start, state.parent_id, state.cursor) for state in result.saved_states] == [
            ("2024-07-02T00:00:00+00:00", "w1", "p1"),
            ("2024-07-03T00:00:00+00:00", None, None),
        ]

    @time_machine.travel("2024-07-10T01:30:00Z", tick=False)
    def test_metrics_retry_resumes_at_the_saved_window_and_drops_samples_on_the_window_end(self):
        window_end = int(datetime(2024, 7, 10, 1, 30, tzinfo=UTC).timestamp())
        result = _run(
            "metrics",
            [
                _projects_page(["p1"]),
                {
                    "data": {
                        "metrics": [
                            {
                                "measurement": "CPU_USAGE",
                                "tags": {"serviceId": "s1", "environmentId": "e1"},
                                "values": [{"ts": window_end - 1800, "value": 0.5}, {"ts": window_end, "value": 0.7}],
                            }
                        ]
                    }
                },
            ],
            # A first sync that an earlier attempt, an hour and a half ago, left in its 07-08 00:00 window.
            # The grid this attempt derives from the current time starts at 01:00, which would skip an hour.
            resume_state=RailwayResumeConfig(window_start="2024-07-08T00:00:00+00:00"),
        )

        assert result.raised is None
        variables = _request_variables(result, 1)
        assert (variables["startDate"], variables["endDate"]) == (
            "2024-07-08T00:00:00+00:00",
            "2024-07-10T01:30:00+00:00",
        )
        assert _batch_ids(result) == [[f"p1:s1:e1:CPU_USAGE:{window_end - 1800}"]]

    @time_machine.travel("2024-07-10T15:00:00Z", tick=False)
    def test_metrics_retry_keeps_the_saved_window_end_for_the_remaining_projects(self):
        result = _run(
            "metrics",
            [_projects_page(["p1", "p2"]), {"data": {"metrics": []}}],
            # p1 finished the 07-10 window, which ended at noon, before the earlier attempt stopped.
            resume_state=RailwayResumeConfig(
                window_start="2024-07-10T00:00:00+00:00", window_end="2024-07-10T12:00:00+00:00", parent_id="p2"
            ),
        )

        assert result.raised is None
        assert len(result.requests) == 2
        variables = _request_variables(result, 1)
        assert (variables["projectId"], variables["startDate"], variables["endDate"]) == (
            "p2",
            "2024-07-10T00:00:00+00:00",
            "2024-07-10T12:00:00+00:00",
        )

    def test_not_authorized_error_matches_non_retryable_catalog(self):
        result = _run("projects", [{"errors": [{"message": "Not Authorized"}], "data": None}])

        assert result.raised is not None
        non_retryable = RailwaySource().get_non_retryable_errors()
        assert any(key in str(result.raised) for key in non_retryable)

    def test_problem_processing_request_error_is_retryable(self):
        # Railway returns this generic message as HTTP 200 + a GraphQL error for what their own
        # support forum confirms is usually a transient backend hiccup — it must retry like the
        # 429/5xx statuses below, not abort the sync on the first occurrence.
        with pytest.raises(RailwayRetryableError):
            railway._raise_for_graphql_errors({"errors": [{"message": "Problem processing request"}]})

    @parameterized.expand([(429,), (500,), (503,)])
    def test_retryable_status_codes(self, status_code):
        result = SourceDriver(RailwaySource(), RailwaySourceConfig(api_token="token")).run(
            "projects", always(ScriptedResponse(status=status_code, json={}))
        )

        assert isinstance(result.raised, RailwayRetryableError)
        assert len(result.requests) > 1

    def test_source_response_shape_per_endpoint(self):
        deployments = _run("deployments", [_projects_page([])]).response
        assert deployments is not None
        assert deployments.primary_keys == ["id"]
        assert deployments.sort_mode == "desc"
        assert deployments.partition_mode == "datetime"
        assert deployments.partition_keys == ["createdAt"]

        members = _run("project_members", [_projects_page([])]).response
        assert members is not None
        # Member ids repeat across projects — dropping the composite key would seed duplicate
        # rows that every later merge multi-matches.
        assert members.primary_keys == ["project_id", "id"]
        assert members.partition_mode is None

        deployment_events = _run("deployment_events", [_projects_page([])]).response
        assert deployment_events is not None
        assert deployment_events.primary_keys == ["deployment_id", "id"]

        backups = _run("volume_instance_backups", [_projects_page([])]).response
        assert backups is not None
        assert backups.primary_keys == ["volume_instance_id", "id"]

    @parameterized.expand(
        [
            ({"data": {"projects": {"edges": []}}}, True, None),
            ({"errors": [{"message": "Not Authorized"}], "data": None}, False, "token"),
            ({"errors": [{"message": "Something else"}], "data": None}, False, "Something else"),
        ]
    )
    def test_validate_credentials(self, payload, expected_valid, expected_message_contains):
        with scripted_network([ScriptedResponse(json=payload)]) as network:
            is_valid, message = validate_credentials("token")

        assert network.requests_log[0].headers["authorization"] == "Bearer token"
        assert is_valid is expected_valid
        if expected_message_contains is None:
            assert message is None
        else:
            assert message is not None and expected_message_contains in message
