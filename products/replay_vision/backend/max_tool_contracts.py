"""The shared contract of the Replay Vision PostHog AI tools: their reply shape, error codes, and arguments."""

from enum import StrEnum
from typing import Annotated

from pydantic import Field

from posthog.schema import MaxRecordingUniversalFilters

from products.replay_vision.backend.facade.contracts import JsonValue

# What the model reads, and the artifact the frontend gets.
type ToolReply = tuple[str, dict[str, JsonValue]]


class ToolError(StrEnum):
    """The `error` value a refused or failed call puts in its artifact. The frontend only checks it is set."""

    ALREADY_RUNNING = "already_running"
    BILLING_SYNC_PENDING = "billing_sync_pending"
    CAPPED = "capped"
    EMBEDDING_UNAVAILABLE = "embedding_unavailable"
    EMPTY_PROMPT = "empty_prompt"
    EMPTY_QUERY = "empty_query"
    ESTIMATE_FAILED = "estimate_failed"
    EXPERIMENT_NOT_WATCHABLE = "experiment_not_watchable"
    INVALID_CONFIG = "invalid_config"
    INVALID_DATE = "invalid_date"
    INVALID_FILTERS = "invalid_filters"
    INVALID_SAMPLING_RATE = "invalid_sampling_rate"
    MISSING_SCANNER_ID = "missing_scanner_id"
    NO_AI_CONSENT = "no_ai_consent"
    NO_CHANGES = "no_changes"
    NO_EXPERIMENT_SCOPE = "no_experiment_scope"
    NO_PROMPT = "no_prompt"
    NO_RECORDINGS = "no_recordings"
    NO_SCANNERS = "no_scanners"
    NO_SESSIONS = "no_sessions"
    NOT_FOUND = "not_found"
    NOT_RETRYABLE = "not_retryable"
    NOTHING_STARTED = "nothing_started"
    QUOTA_EXHAUSTED = "quota_exhausted"
    START_FAILED = "start_failed"
    TOO_MANY_SESSIONS = "too_many_sessions"
    UNEXPECTED_ERROR = "unexpected_error"
    VARIANTS_WITHOUT_EXPERIMENT = "variants_without_experiment"


def refusal(error: ToolError, message: str, **artifact: JsonValue) -> ToolReply:
    return message, {"error": error.value, **artifact}


def scanner_not_found(scanner_id: str) -> ToolReply:
    # A scanner the caller can't read gets the same reply, so the tool never reveals that it exists.
    return refusal(ToolError.NOT_FOUND, f"Scanner {scanner_id} not found.")


def observation_not_found(observation_id: str) -> ToolReply:
    return refusal(
        ToolError.NOT_FOUND,
        f"Observation {observation_id} not found. Pass an `observation_id`, not a recording's `session_id`.",
    )


def scan_not_found(scan_id: str) -> ToolReply:
    return refusal(ToolError.NOT_FOUND, f"Scan {scan_id} not found.")


def no_ai_consent() -> ToolReply:
    return refusal(
        ToolError.NO_AI_CONSENT,
        "This organization hasn't enabled AI analysis of recordings, which Replay Vision needs. "
        "An admin can turn it on in organization settings.",
    )


def billing_sync_pending(lead: str) -> ToolReply:
    return refusal(
        ToolError.BILLING_SYNC_PENDING,
        f"{lead}: this organization's billing details are still loading. Try again in a minute.",
    )


def too_many_running(lead: str) -> ToolReply:
    return refusal(
        ToolError.CAPPED,
        f"{lead}: too many scans are already running for this project. Try again in a few minutes.",
    )


def unexpected_error(action: str) -> ToolReply:
    # The model may relay this to the user, so it never carries the exception text.
    return refusal(ToolError.UNEXPECTED_ERROR, f"Something went wrong {action}. Please try again.")


# Arguments more than one tool takes, described once so every tool tells the model the same thing.

ScannerId = Annotated[
    str,
    Field(description="The id of a saved Replay Vision scanner. list_replay_vision_scanners turns a name into one."),
]

ObservationId = Annotated[
    str,
    Field(
        description=(
            "The `observation_id` of one observation, from search_replay_vision_observations or "
            "get_replay_vision_scan_results. A recording's `session_id` does not work here."
        )
    ),
]

SessionIds = Annotated[
    list[str],
    Field(
        description=(
            "Session recording ids: the `session_id` values that filter_session_recordings or "
            "search_replay_vision_observations return. Ask the user rather than guessing if you don't have them. "
            "Don't substitute the recording open in the player for one the user asked about."
        )
    ),
]

MinScore = Annotated[float | None, Field(description="Scorers only: keep scores at or above this value.")]

MaxScore = Annotated[float | None, Field(description="Scorers only: keep scores at or below this value.")]

_FILTERS_SHAPE = (
    "Which recordings the scanner picks up, in the same shape as filter_session_recordings takes. Dates, "
    "ordering and session ids don't apply: the schedule controls time, so leave them out."
)

NewRecordingsFilters = Annotated[
    MaxRecordingUniversalFilters | None,
    Field(description=f"{_FILTERS_SHAPE} Leave unset to scan every recording."),
]

ChangedRecordingsFilters = Annotated[
    MaxRecordingUniversalFilters | None,
    Field(description=f"Replaces the scanner's selection. {_FILTERS_SHAPE} Leave unset to keep the current one."),
]

SamplingRate = Annotated[
    float, Field(description="Fraction of matching recordings to scan, 0 to 1. Lower this to control spend.")
]

ChangedSamplingRate = Annotated[
    float | None,
    Field(
        description=(
            "A fraction of matching recordings to scan, 0 to 1, in place of the scanner's own. "
            "Leave unset to keep its own."
        )
    ),
]
