"""Terminal-observation error taxonomy; sited outside `temporal/` so the model can import it without temporalio."""

from enum import StrEnum

from posthog.dataclasses import frozen


class IneligibleSessionKind(StrEnum):
    """Reason a scanner couldn't be applied to a session — not a failure, the session doesn't qualify."""

    NO_RECORDING = "no_recording"
    TOO_SHORT = "too_short"
    TOO_INACTIVE = "too_inactive"
    TOO_LONG = "too_long"
    NO_EVENTS = "no_events"
    # Replay metadata exists but the snapshot blocks hold nothing renderable, so there is no video to analyze.
    # Usually a property of the recording, but it can be a timing artifact (snapshots still ingesting, a
    # backfill landing late), so the retry endpoint accepts ineligible rows and the UI offers a retry here.
    NO_SNAPSHOTS = "no_snapshots"
    # The recording's snapshot blocks exceed the rasterizer's size cap, so the render is refused before it starts.
    # This is a fixed property of the recording, so no retry can make the scan succeed.
    TOO_LARGE = "too_large"
    # An experiment scanner's session whose person the exposure data does not attribute to a watched
    # variant: never exposed, exposed only outside the selected variants, or set aside as
    # multiple-variant. Also a session outside the experiment's run: ended before the person's first
    # exposure, or after the experiment ended. Decided before any model call, so it costs no credits.
    NOT_EXPOSED = "not_exposed"
    # An experiment scanner whose experiment cannot answer for its exposed population right now
    # (deleted, a removed flag or variant, or no principal with access). The sweep disables the
    # scanner when the experiment is gone for good; this covers the scans already in flight.
    EXPERIMENT_UNRESOLVED = "experiment_unresolved"


class FailureKind(StrEnum):
    """User-facing classification of a failed observation; drives the frontend description + advice."""

    PROVIDER_TRANSIENT = "provider_transient"  # AI provider outage / rate limit / network; retry usually helps
    PROVIDER_REJECTED = "provider_rejected"  # AI provider couldn't process the video — won't recover
    RASTERIZATION_FAILED = "rasterization_failed"  # Rasterizer couldn't render this recording — known issue
    VALIDATION_FAILED = "validation_failed"  # LLM output didn't match the scanner schema after internal retries
    INFRA_TRANSIENT = "infra_transient"  # PostHog-side dependency was slow or at capacity; retry usually helps
    INTERNAL_ERROR = "internal_error"  # Unclassified / bug paths — user can't fix
    ORPHANED = "orphaned"  # Workflow died without reaching a terminal state (timeout, terminate); set by the reaper
    PII_DETECTED = "pii_detected"  # The answer still held personal data the scanner didn't ask for after one rewrite

    @property
    def is_retryable(self) -> bool:
        """Whether Temporal should re-run the activity that raised this. Only the two transient kinds recover on their own."""
        return self in (FailureKind.PROVIDER_TRANSIENT, FailureKind.INFRA_TRANSIENT)


class ConsentKind(StrEnum):
    # Kept out of IneligibleSessionKind on purpose: this is a policy abort, not a session-eligibility reason,
    # so it stays off the DB `error_reason` help text / OpenAPI taxonomy. Surfaced as INELIGIBLE all the same.
    NO_AI_CONSENT = "no_ai_consent"


ErrorKind = FailureKind | IneligibleSessionKind | ConsentKind

# Every kind a row marked INELIGIBLE can carry, so telemetry labels consent aborts instead of calling them unknown.
INELIGIBLE_KINDS: frozenset[ErrorKind] = frozenset((*IneligibleSessionKind, *ConsentKind))

ALL_ERROR_KINDS: tuple[ErrorKind, ...] = (*FailureKind, *IneligibleSessionKind, *ConsentKind)

_KINDS_BY_VALUE: dict[str, ErrorKind] = {kind.value: kind for kind in ALL_ERROR_KINDS}


@frozen
class ErrorReason:
    """A stored `error_reason` split at its first colon, as the frontend splits it."""

    # None when the text has no colon, or the part before it names no kind this code knows.
    kind: ErrorKind | None
    # The text before the first colon, or the whole text when there is no colon.
    raw_kind: str
    message: str


# Takes `str` because the workflow passes the kind it reads back off a Temporal error payload.
def encode_error_reason(kind: str, message: str) -> str:
    """`kind:message`; the frontend splits on the first colon to render the kind as a badge."""
    return f"{kind}:{message}"


def parse_error_reason(error_reason: str) -> ErrorReason:
    raw_kind, separator, message = error_reason.partition(":")
    return ErrorReason(kind=_KINDS_BY_VALUE.get(raw_kind) if separator else None, raw_kind=raw_kind, message=message)


# Shared by the model field and the API serializer so the documented vocabulary can't drift from the enums.
ERROR_REASON_HELP_TEXT = (
    "Populated on terminal non-success statuses; formatted as `kind:human-readable message`. "
    f"For `ineligible`, kind is one of {' / '.join(IneligibleSessionKind)}. "
    f"For `failed`, kind is one of {' / '.join(FailureKind)}."
)
