import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, Optional

import requests
import structlog
from structlog.types import FilteringBoundLogger

from products.warehouse_sources.sources.expo.settings import (
    EXPO_ENDPOINTS,
    OBSERVE_RETENTION,
    ExpoEndpointConfig,
    build_query,
)
from products.warehouse_sources.sources.sdk import (
    ResumableSourceManager,
    SourceResponse,
    format_datetime,
    frozen,
    make_tracked_session,
    redact_literal_values,
    resolve_incremental_start,
)

EXPO_GRAPHQL_URL = "https://api.expo.dev/graphql"
PAGE_SIZE = 100
REQUEST_TIMEOUT_SECONDS = 60

# Expo types `viewer` as `User`, so it does not resolve for robot or SSO user tokens.
# `meActor` returns the `Actor` interface, which covers every account type.
_ACTOR_QUERY = "query PostHogExpoActor { meActor { id } }"
_REJECTED_TOKEN_HINT = "Create a new one at expo.dev under Access tokens."
# `get_non_retryable_errors` in source.py matches sync errors that start with this prefix.
_API_ERROR_PREFIX = "Expo API error: "
PROJECT_NOT_FOUND_ERROR = f"{_API_ERROR_PREFIX}Expo project not found or inaccessible"
REPEATED_CURSOR_ERROR = f"{_API_ERROR_PREFIX}Expo returned the same page cursor twice"
OBSERVE_NOT_IN_PLAN_ERROR = f"{_API_ERROR_PREFIX}Expo Observe is not available on this account's plan"
# Error codes Expo sets in `extensions.errorCode` when the account's plan does not include Observe.
# eas-cli matches the same codes in `src/observe/planGating.ts`.
_OBSERVE_PLAN_GATE_ERROR_CODES = frozenset(
    {"EAS_OBSERVE_PLAN_UPGRADE_REQUIRED", "EAS_OBSERVE_FEATURE_NOT_AVAILABLE_IN_FREE_TIER"}
)
_MAX_ERROR_DETAIL_CHARS = 200

logger = structlog.get_logger(__name__)


class ExpoAPIError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class ExpoResumeConfig:
    offset: int = 0
    # Relay cursor of the next page, for the cursor collections.
    after: Optional[str] = None
    # A cursor is only valid for the time window it was read with, so a resume reuses the window.
    start_time: Optional[str] = None
    end_time: Optional[str] = None


def _get_session(access_token: str) -> requests.Session:
    return make_tracked_session(
        headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
        redact_values=(access_token,),
    )


def _run_query(session: requests.Session, query: str, variables: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    response = session.post(
        EXPO_GRAPHQL_URL,
        json={"query": query, "variables": variables or {}},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    payload = response.json()
    # GraphQL reports application errors in a 200 response, so status alone says nothing.
    errors = payload.get("errors")
    if errors:
        message = "; ".join(str(error.get("message", error)) for error in errors)
        if any((error.get("extensions") or {}).get("errorCode") in _OBSERVE_PLAN_GATE_ERROR_CODES for error in errors):
            raise ExpoAPIError(f"{OBSERVE_NOT_IN_PLAN_ERROR}: {message}")
        raise ExpoAPIError(f"{_API_ERROR_PREFIX}{message}")
    return payload.get("data") or {}


def _error_detail(error: Exception, access_token: str) -> str:
    # Expo's error text goes into logs and into the message the user sees, so mask the token in case Expo echoes it.
    detail = redact_literal_values(str(error), (access_token,)).removeprefix(_API_ERROR_PREFIX)
    return detail[:_MAX_ERROR_DETAIL_CHARS].rstrip(".")


def validate_credentials(access_token: str, project_id: str) -> tuple[bool, Optional[str]]:
    session = _get_session(access_token)
    try:
        data = _run_query(session, _ACTOR_QUERY)
    except ExpoAPIError as error:
        detail = _error_detail(error, access_token)
        logger.warning("expo_source.validate_credentials_failed", cause="token_graphql_error", error=detail)
        return False, f"Expo rejected this access token ({detail}). {_REJECTED_TOKEN_HINT}"
    except requests.HTTPError as error:
        status = error.response.status_code if error.response is not None else None
        logger.warning("expo_source.validate_credentials_failed", cause="token_http_error", status_code=status)
        if status in (401, 403):
            return False, f"Expo rejected this access token (HTTP {status}). {_REJECTED_TOKEN_HINT}"
        return False, f"Expo returned an unexpected error ({status}) while checking this access token."
    except Exception as error:
        logger.warning("expo_source.validate_credentials_failed", cause="token_unreachable", error=type(error).__name__)
        return False, "Could not reach the Expo API. Check your connection and try again."

    if not (data.get("meActor") or {}).get("id"):
        logger.warning("expo_source.validate_credentials_failed", cause="token_no_actor")
        return False, f"Expo did not return an account for this access token. {_REJECTED_TOKEN_HINT}"

    try:
        # A valid token still needs access to this specific project, so probe one row.
        project_data = _run_query(
            session,
            build_query("builds"),
            {"appId": project_id, "offset": 0, "limit": 1},
        )
        if (project_data.get("app") or {}).get("byId") is None:
            raise ExpoAPIError("Expo project not found")
    except (ExpoAPIError, requests.HTTPError) as error:
        logger.warning(
            "expo_source.validate_credentials_failed",
            cause="project_inaccessible",
            error=_error_detail(error, access_token),
        )
        return False, (
            "Expo could not read this project. Check the project ID, and that the token's account owns it. "
            "Run `eas project:info` to see the ID."
        )
    except Exception as error:
        logger.warning(
            "expo_source.validate_credentials_failed", cause="project_unreachable", error=type(error).__name__
        )
        return False, "Could not reach the Expo API. Check your connection and try again."

    return True, None


def _app(data: dict[str, Any]) -> dict[str, Any]:
    app = (data.get("app") or {}).get("byId")
    if app is None:
        raise ExpoAPIError(PROJECT_NOT_FOUND_ERROR)
    return app


@frozen
class ObserveWindow:
    start_time: str
    end_time: str


def _time_window(
    resume_config: Optional[ExpoResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> ObserveWindow:
    if resume_config is not None and resume_config.start_time and resume_config.end_time:
        return ObserveWindow(start_time=resume_config.start_time, end_time=resume_config.end_time)

    now = datetime.now(UTC)
    start = resolve_incremental_start(
        should_use_incremental_field,
        db_incremental_field_last_value,
        default=OBSERVE_RETENTION,
        floor=now - OBSERVE_RETENTION,
        now=now,
    )
    return ObserveWindow(
        start_time=format_datetime(start, "iso_z_millis"), end_time=format_datetime(now, "iso_z_millis")
    )


def _get_connection_rows(
    session: requests.Session,
    project_id: str,
    config: ExpoEndpointConfig,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[ExpoResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    query = build_query(config.name)
    resume_config = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    after = resume_config.after if resume_config is not None else None
    if after is not None:
        logger.debug(f"Expo: resuming {config.name} from a saved cursor")

    variables: dict[str, Any] = {"appId": project_id, "first": PAGE_SIZE}
    window: Optional[ObserveWindow] = None
    if config.time_window:
        window = _time_window(resume_config, should_use_incremental_field, db_incremental_field_last_value)
        variables.update(startTime=window.start_time, endTime=window.end_time)

    seen_cursors: set[str] = set()
    while True:
        connection = _app(_run_query(session, query, {**variables, "after": after}))
        for field in config.collection_path:
            connection = connection.get(field) or {}

        rows = [edge["node"] for edge in connection.get("edges") or [] if edge.get("node")]
        page_info = connection.get("pageInfo") or {}
        end_cursor = page_info.get("endCursor")
        next_cursor = end_cursor if page_info.get("hasNextPage") else None
        if next_cursor is not None:
            if next_cursor in seen_cursors:
                raise ExpoAPIError(f"{REPEATED_CURSOR_ERROR} for {config.name}")
            seen_cursors.add(next_cursor)

        # The last page is staged too, so a resume after its rows are written asks for the page after
        # it and reads nothing again.
        if end_cursor and end_cursor != after:
            resumable_source_manager.save_state(
                ExpoResumeConfig(
                    after=end_cursor,
                    start_time=window.start_time if window else None,
                    end_time=window.end_time if window else None,
                )
            )
        if rows:
            yield rows
        elif next_cursor:
            resumable_source_manager.safe_point()

        if not next_cursor:
            break
        after = next_cursor


def get_rows(
    access_token: str,
    project_id: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[ExpoResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
) -> Iterator[list[dict[str, Any]]]:
    config = EXPO_ENDPOINTS[endpoint]
    session = _get_session(access_token)

    if config.pagination == "cursor":
        yield from _get_connection_rows(
            session,
            project_id,
            config,
            logger,
            resumable_source_manager,
            should_use_incremental_field,
            db_incremental_field_last_value,
        )
        return

    query = build_query(endpoint)
    collection = config.collection_path[0]

    resume_config = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    offset = resume_config.offset if resume_config is not None else 0
    if resume_config is not None:
        logger.debug(f"Expo: resuming {endpoint} from offset {offset}")

    while True:
        data = _run_query(session, query, {"appId": project_id, "offset": offset, "limit": PAGE_SIZE})
        items = _app(data).get(collection) or []

        if items:
            yield items

        if len(items) < PAGE_SIZE:
            break

        offset += PAGE_SIZE
        # Saved after the batch is yielded: a crash re-reads the last page, which merge dedupes.
        resumable_source_manager.save_state(ExpoResumeConfig(offset=offset))


def expo_source(
    access_token: str,
    project_id: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[ExpoResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
) -> SourceResponse:
    config = EXPO_ENDPOINTS[endpoint]
    sort_mode = config.sort_mode
    # The ascending sort is a promise only an incremental run needs, so a full refresh makes none.
    if sort_mode == "asc" and not should_use_incremental_field:
        sort_mode = None

    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(
            access_token=access_token,
            project_id=project_id,
            endpoint=endpoint,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
        ),
        primary_keys=list(config.primary_keys),
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        sort_mode=sort_mode,
    )
