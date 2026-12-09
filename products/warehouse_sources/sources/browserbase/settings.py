from dataclasses import dataclass, field
from typing import Literal

from products.warehouse_sources.sources.sdk import DependentEndpointConfig, IncrementalField

# The agent endpoints wrap their rows in `data` and hand back the next page token in
# `nextCursor`, which is fed back as `cursor`.
CURSOR_PATH = "nextCursor"
CURSOR_PARAM = "cursor"

# Largest `limit` those endpoints accept, so a sync makes as few round trips as it can.
MAX_PAGE_SIZE = 1000

# The functions and downloads endpoints page with `offset`/`limit` and cap `limit` at 100.
OFFSET_PAGE_SIZE = 100


@dataclass(frozen=True)
class BrowserbaseEndpointConfig:
    name: str
    path: str
    # Field to partition Delta files by. Must be a stable creation-time timestamp so a row never
    # moves between partitions (Browserbase mutates `updatedAt`/`endedAt`, so those are unsafe).
    partition_key: str | None = None
    # Incremental cursor candidates. Left empty for every Browserbase endpoint. The session,
    # project and log endpoints expose no server-side timestamp filter at all. The agent
    # endpoints do accept `startAt`/`endAt`, but both filter on *creation* time while the rows
    # keep changing after creation — a run walks PENDING to RUNNING to COMPLETED, and an agent's
    # prompt can be edited — so a creation-time cursor would freeze every row at the state it
    # had when it was first seen. The downloads filter (`createdAfter`) applies per session, so a
    # run still makes one request per session; it would save no requests. Full refresh is the
    # honest strategy.
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    should_sync_default: bool = True
    # jsonpath to the row list, for the endpoints that wrap rows in an envelope. None where the
    # whole response body is the rows.
    data_selector: str | None = None
    # "cursor" for the endpoints that take `cursor`/`limit`, "offset" for the ones that take
    # `offset`/`limit`. None for the rest, which return the whole collection in one response.
    pagination: Literal["cursor", "offset"] | None = None
    # `/projects/{id}/usage` answers with a single object rather than a row list, so the
    # fail-loud list-shape check does not apply to it.
    returns_object: bool = False
    # Read only by the fan-out helper's protocol. Browserbase's fan-out parents and children take
    # no page-size param, so no request ever sends it.
    page_size: int = MAX_PAGE_SIZE
    default_incremental_field: str | None = None
    fanout: DependentEndpointConfig | None = None


BROWSERBASE_ENDPOINTS: dict[str, BrowserbaseEndpointConfig] = {
    "sessions": BrowserbaseEndpointConfig(
        name="sessions",
        path="/sessions",
        partition_key="createdAt",
        primary_keys=["id"],
    ),
    "projects": BrowserbaseEndpointConfig(
        name="projects",
        path="/projects",
        partition_key="createdAt",
        primary_keys=["id"],
    ),
    "agents": BrowserbaseEndpointConfig(
        name="agents",
        path="/agents",
        partition_key="createdAt",
        primary_keys=["agentId"],
        data_selector="data",
        pagination="cursor",
    ),
    "agent_runs": BrowserbaseEndpointConfig(
        name="agent_runs",
        path="/agents/runs",
        partition_key="createdAt",
        primary_keys=["runId"],
        data_selector="data",
        pagination="cursor",
    ),
    "project_usage": BrowserbaseEndpointConfig(
        name="project_usage",
        path="/projects/{project_id}/usage",
        # The usage body is a bare {browserMinutes, proxyBytes} object with no id and no
        # timestamp: the project it was read for is the whole key, and there is nothing stable
        # to partition on.
        primary_keys=["projectId"],
        returns_object=True,
        fanout=DependentEndpointConfig(
            parent_name="projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "projectId"},
        ),
    ),
    "session_logs": BrowserbaseEndpointConfig(
        name="session_logs",
        path="/sessions/{session_id}/logs",
        # Log lines carry no id of their own, so a CDP message is identified by the session and
        # page it ran on, its method, and when it fired. `timestamp` is epoch milliseconds rather
        # than a datetime, so it cannot serve as a partition key.
        primary_keys=["sessionId", "pageId", "method", "timestamp"],
        # One request per session, over a session list the API returns unpaginated, with the raw
        # CDP request and response bodies in every row. Too heavy to turn on for everyone.
        should_sync_default=False,
        fanout=DependentEndpointConfig(
            parent_name="sessions",
            resolve_param="session_id",
            resolve_field="id",
            # Log rows already carry `sessionId`, but copying the parent id down under the same
            # name keeps the primary key intact even for a row that omits it.
            include_from_parent=["id"],
            parent_field_renames={"id": "sessionId"},
            child_response_actions=[{"status_code": 410, "action": "ignore"}],
        ),
    ),
    "agent_run_messages": BrowserbaseEndpointConfig(
        name="agent_run_messages",
        path="/agents/runs/{run_id}/messages",
        partition_key="createdAt",
        # Message ids are only documented as a paging position within a run, so the run is part
        # of the key.
        primary_keys=["runId", "id"],
        data_selector="data",
        # One request per run, and tool results can carry whole files inline. Too heavy to turn on
        # for everyone.
        should_sync_default=False,
        fanout=DependentEndpointConfig(
            parent_name="agent_runs",
            resolve_param="run_id",
            resolve_field="runId",
            include_from_parent=["runId"],
            parent_field_renames={"runId": "runId"},
            parent_params={"limit": MAX_PAGE_SIZE},
            # `all` returns every message of the run in one response. The `since` cursor it
            # replaces never turns null at the end, so it cannot end a page walk.
            child_params={"all": "true"},
        ),
    ),
    "functions": BrowserbaseEndpointConfig(
        name="functions",
        path="/functions",
        partition_key="createdAt",
        primary_keys=["id"],
        data_selector="data",
        pagination="offset",
    ),
    "function_invocations": BrowserbaseEndpointConfig(
        name="function_invocations",
        path="/functions/versions/{version_id}/invocations",
        partition_key="createdAt",
        primary_keys=["id"],
        data_selector="results",
        pagination="offset",
        fanout=DependentEndpointConfig(
            parent_name="function_versions",
            resolve_param="version_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "versionId"},
        ),
    ),
    "downloads": BrowserbaseEndpointConfig(
        name="downloads",
        # `sessionId` is a required query filter, so the session list drives the requests.
        path="/downloads?sessionId={session_id}",
        partition_key="createdAt",
        primary_keys=["sessionId", "id"],
        data_selector="downloads",
        pagination="offset",
        # One request per session, over a session list the API returns unpaginated.
        should_sync_default=False,
        fanout=DependentEndpointConfig(
            parent_name="sessions",
            resolve_param="session_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "sessionId"},
            child_response_actions=[{"status_code": 410, "action": "ignore"}],
        ),
    ),
    "session_replay_pages": BrowserbaseEndpointConfig(
        name="session_replay_pages",
        path="/sessions/{session_id}/replays",
        # Page ids are only tab positions within one session's replay, and the start and end times
        # are milliseconds from session start, so there is nothing to partition on.
        primary_keys=["sessionId", "pageId"],
        data_selector="pages",
        # One request per session, over a session list the API returns unpaginated.
        should_sync_default=False,
        fanout=DependentEndpointConfig(
            parent_name="sessions",
            resolve_param="session_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "sessionId"},
            # A session created with `recordSession: false`, or past the 30-day recording retention,
            # answers 404 "Replay not found". That must skip the session, not fail the sync.
            child_response_actions=[
                {"status_code": 404, "action": "ignore"},
                {"status_code": 410, "action": "ignore"},
            ],
        ),
    ),
    "function_builds": BrowserbaseEndpointConfig(
        name="function_builds",
        path="/functions/builds",
        partition_key="createdAt",
        primary_keys=["id"],
        data_selector="data",
        pagination="offset",
    ),
    "function_build_logs": BrowserbaseEndpointConfig(
        name="function_build_logs",
        path="/functions/builds/{build_id}/logs",
        # Build log lines carry no id of their own. `timestamp` is a number rather than a
        # datetime, so it cannot serve as a partition key.
        primary_keys=["buildId", "timestamp", "message"],
        data_selector="logs",
        # One request per build.
        should_sync_default=False,
        fanout=DependentEndpointConfig(
            parent_name="function_builds",
            resolve_param="build_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "buildId"},
            # Builds carry an `expiresAt`, so an old build listed by the parent can have no logs left.
            child_response_actions=[
                {"status_code": 404, "action": "ignore"},
                {"status_code": 410, "action": "ignore"},
            ],
        ),
    ),
}

# Fan-out parents that are not tables of their own. Invocations can only be listed per function
# version, and versions only per function.
INTERMEDIATE_ENDPOINTS: dict[str, BrowserbaseEndpointConfig] = {
    "function_versions": BrowserbaseEndpointConfig(
        name="function_versions",
        path="/functions/{function_id}/versions",
        data_selector="results",
        pagination="offset",
        fanout=DependentEndpointConfig(
            parent_name="functions",
            resolve_param="function_id",
            resolve_field="id",
            include_from_parent=[],
        ),
    ),
}

ENDPOINTS = tuple(BROWSERBASE_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in BROWSERBASE_ENDPOINTS.items()
}
