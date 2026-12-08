import datetime as dt
from typing import Annotated, Any, TypedDict
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from products.replay_vision.backend.core.scanners.base import SignalFinding
from products.replay_vision.backend.core.scanners.classifier import ClassifierOutput
from products.replay_vision.backend.core.scanners.experiment import ExperimentOutput
from products.replay_vision.backend.core.scanners.monitor import MonitorOutput
from products.replay_vision.backend.core.scanners.scorer import ScorerOutput
from products.replay_vision.backend.core.scanners.summarizer import SummarizerOutput
from products.replay_vision.backend.facade.contracts import MAX_SESSION_ID_LENGTH
from products.replay_vision.backend.models.replay_observation import ObservationTrigger
from products.replay_vision.backend.models.replay_scanner import ScannerType
from products.replay_vision.backend.temporal.snapshots import (
    BackfillScannerSnapshot as BackfillScannerSnapshot,
    ScannerSnapshot as ScannerSnapshot,
)

AnyScannerOutput = Annotated[
    ClassifierOutput | ExperimentOutput | MonitorOutput | ScorerOutput | SummarizerOutput,
    Field(discriminator="scanner_type"),
]


class EmittedSignal(BaseModel, frozen=True):
    """One side-mission finding that reached the Signals product. Carries what a reader needs to name the
    finding and what the ranking needs to weigh it, and deliberately not the finding's full description: that
    prose quotes on-screen text, which has no place on a feed card seen out of context."""

    problem_type: str
    headline: str
    confidence: float = Field(ge=0, le=1)


class ScannerResult(BaseModel, frozen=True):
    """Result data of a completed observation, persisted into `ReplayObservation.scanner_result`."""

    model_output: AnyScannerOutput
    signals_count: int = Field(default=0, ge=0)
    # The problem type of each signal actually emitted, in emission order and with repeats kept, so the
    # highlight feed can count the kinds of issue a row carries. Empty on non-signal rows and on old rows.
    signal_problem_types: list[str] = Field(default_factory=list)
    # The same signals with their headline and confidence, so the feed can name them rather than count them
    # and can rank a weak finding below a strong one. Empty on non-signal rows and on rows scanned before
    # this shipped; `signal_problem_types` stays because those older rows carry only it.
    signal_summaries: list[EmittedSignal] = Field(default_factory=list)
    # Experiment scanners only. The variant comes from the exposure data, never from the model, so
    # readouts that group by it cannot disagree with the prompt's framing. Null on rows scanned
    # before attribution shipped, which readouts count as unattributed.
    experiment_variant: str | None = None
    # From the session metadata the scan already fetched, so the variants readout needs no
    # ClickHouse query per page load.
    session_duration_s: float | None = None


class ApplyScannerInputs(BaseModel, frozen=True):
    """Input to ApplyScannerWorkflow."""

    scanner_id: UUID
    session_id: str = Field(min_length=1, max_length=MAX_SESSION_ID_LENGTH)
    team_id: int
    triggered_by: ObservationTrigger
    triggered_by_user_id: int | None = None
    # Set only for backfill-triggered applies; routes observation creation to the backfill's frozen snapshot.
    backfill_id: UUID | None = None
    # The balanced per-variant rates the dispatching tick sampled at, recorded onto the
    # observation's snapshot (experiment scanners with balancing on; None otherwise).
    variant_sampling_rates: dict[str, float] | None = None


class CreateObservationInputs(BaseModel, frozen=True):
    scanner_id: UUID
    team_id: int
    session_id: str = Field(min_length=1, max_length=MAX_SESSION_ID_LENGTH)
    triggered_by: ObservationTrigger
    triggered_by_user_id: int | None
    workflow_id: str
    backfill_id: UUID | None = None
    variant_sampling_rates: dict[str, float] | None = None


class CreateObservationOutput(BaseModel, frozen=True):
    # `was_created=False` means no row was persisted (either the row already existed, or the org's monthly quota is exhausted); the caller should no-op.
    observation_id: UUID | None
    was_created: bool
    scanner_type: ScannerType
    # Whether the scan's scope names an experiment, so the workflow can gate variant attribution on
    # the scope rather than the scanner type. Recorded here because the workflow needs the answer to
    # be deterministic across replays, and reading a scope in workflow code would not be.
    #
    # `None` means the field predates this change. A history written before it deserializes to None
    # on replay, and the workflow then falls back to the scanner type, which is what that run was
    # gated on when it started. Defaulting to False instead would skip attribution for an in-flight
    # experiment scan and leave its session unlabeled.
    watches_experiment: bool | None = None
    # The row's `created_at` for this attempt, which a retry resets, so a write from an earlier attempt that
    # outlived its workflow cannot land on the retry. None in histories and callers that predate it, unfenced.
    attempt_created_at: dt.datetime | None = None


class MarkObservationRunningInputs(BaseModel, frozen=True):
    observation_id: UUID
    attempt_created_at: dt.datetime | None = None


# Coarse progress phases, surfaced live via ApplyScannerWorkflow's `get_progress` query and streamed over SSE.
OBSERVATION_PHASE_ORDER = ("queued", "fetching", "rendering", "uploading", "analyzing", "finalizing")
OBSERVATION_PHASE_INDEX = {phase: index for index, phase in enumerate(OBSERVATION_PHASE_ORDER)}


class ObservationProgress(TypedDict):
    """Live progress snapshot returned by ApplyScannerWorkflow's `get_progress` query, streamed to the client over SSE."""

    phase: str  # one of OBSERVATION_PHASE_ORDER
    step: int  # index of `phase` in OBSERVATION_PHASE_ORDER
    total_steps: int  # len(OBSERVATION_PHASE_ORDER)
    rasterizer_workflow_id: str | None  # set while rendering, so the stream can read the child's frame heartbeats
    # Workflow-clock epoch seconds, so a client that joins mid-phase still sees the true elapsed time.
    phase_started_at: float | None


class MarkObservationFailedInputs(BaseModel, frozen=True):
    observation_id: UUID
    # `kind:message` — kind is one of FailureKind values.
    error_reason: str
    scanner_type: ScannerType
    attempt_created_at: dt.datetime | None = None


class MarkObservationIneligibleInputs(BaseModel, frozen=True):
    observation_id: UUID
    # `kind:message` — kind is one of IneligibleSessionKind values.
    error_reason: str
    scanner_type: ScannerType
    attempt_created_at: dt.datetime | None = None


class FetchSessionEventsInputs(BaseModel, frozen=True):
    observation_id: UUID
    team_id: int
    session_id: str
    attempt_created_at: dt.datetime | None = None


class FetchSessionNetworkInputs(BaseModel, frozen=True):
    observation_id: UUID
    team_id: int
    session_id: str
    attempt_created_at: dt.datetime | None = None


class EventTable(BaseModel, frozen=True):
    """A column-oriented analytics-event table; every row's arity matches `len(columns)`."""

    columns: list[str]
    rows: list[list[Any]]

    @model_validator(mode="after")
    def _rows_match_columns(self) -> "EventTable":
        column_count = len(self.columns)
        for index, row in enumerate(self.rows):
            if len(row) != column_count:
                raise ValueError(f"rows[{index}] has {len(row)} values but columns has {column_count}")
        return self

    def as_dicts(self) -> list[dict[str, Any]]:
        """Zip columns and rows into per-event dicts for prompt-template rendering; drops null/empty values so sparse events render compactly."""
        # Explicit `is None` (not membership) so 0/False are never dropped via `0 == False`.
        return [
            {
                column: value
                for column, value in zip(self.columns, row)
                if value is not None and value != "" and value != [] and value != {}
            }
            for row in self.rows
        ]


class SessionMetadata(BaseModel, frozen=True):
    """Session-level context exposed to the LLM prompt."""

    start_time: dt.datetime
    end_time: dt.datetime
    duration_seconds: float
    # ClickHouse derives these from `sum(active_milliseconds)/1000`, so they're floats in practice (e.g. 30.5s).
    active_seconds: float | None = None
    inactive_seconds: float | None = None
    click_count: int | None = None
    keypress_count: int | None = None
    mouse_activity_count: int | None = None
    start_url: str | None = None
    console_error_count: int | None = None
    # A native mobile recording or a touch web browser. Gates the gestures guidance; not shown as metadata.
    touch: bool = False

    def as_prompt_dict(self) -> dict[str, Any]:
        """Drop unset (None) fields so the prompt isn't padded with `null`s."""
        return self.model_dump(mode="json", exclude_none=True, exclude={"touch"})


class SessionGroup(BaseModel, frozen=True):
    """One group the recorded session belongs to, ready to render: the group type's label and the group's name."""

    label: str
    name: str


class SessionIdentity(BaseModel, frozen=True):
    """Who the recorded session belongs to, resolved from the customer's own person and group data.

    Kept separate from `SessionMetadata` because it is personal data: it is rendered into the prompt so a
    scanner can attribute the session, and the preamble governs whether the model may name it in output.
    """

    person_email: str | None = None
    person_name: str | None = None
    person_organization: str | None = None
    groups: list[SessionGroup] = Field(default_factory=list)

    def as_prompt_dict(self) -> dict[str, Any] | None:
        """Renderable form, or None when nothing was resolved so the preamble omits the block entirely.

        Unset fields stay in as `None` rather than being dropped: the template renders under `StrictUndefined`,
        where a missing key raises instead of reading as falsy.
        """
        if not self.person_email and not self.person_name and not self.person_organization and not self.groups:
            return None
        return self.model_dump(mode="json")


class ScannerLlmInputs(BaseModel, frozen=True):
    """Per-session analytics events + recording metadata, stashed in Redis between activities."""

    session_id: str
    team_id: int
    events: EventTable
    # Reverse mappings: `url_1` -> actual URL, `window_1` -> actual window UUID.
    url_mapping: dict[str, str] = Field(default_factory=dict)
    window_mapping: dict[str, str] = Field(default_factory=dict)
    event_timestamps: dict[str, int] = Field(default_factory=dict)
    # True when the session hit the fetch row cap, so the event lookups can't see the whole session.
    events_truncated: bool = False
    # Customer product context rendered into the preamble; empty for teams without core memory / descriptions.
    product_context: str = ""
    # Session-scoped custom-event descriptions, ordered by in-session frequency.
    event_descriptions: dict[str, str] = Field(default_factory=dict)
    metadata: SessionMetadata
    # Carried for signal emission, not the prompt — kept off `SessionMetadata` so it never reaches the LLM.
    distinct_id: str | None = None
    # Who the session belongs to. Rendered into the preamble, and persisted onto the observation row.
    identity: SessionIdentity = Field(default_factory=SessionIdentity)
    # Group keys by group type index, for the observation row's group attribution.
    group_keys: dict[int, str] = Field(default_factory=dict)
    # `$geoip_*` of the recorded session, for the emitted event. Kept off `SessionIdentity` so it never reaches the LLM.
    session_geoip: dict[str, str] = Field(default_factory=dict)


class EnsureSessionAssetInputs(BaseModel, frozen=True):
    team_id: int
    session_id: str


class EnsureSessionAssetOutput(BaseModel, frozen=True):
    asset_id: int


class UploadVideoToGeminiInputs(BaseModel, frozen=True):
    asset_id: int


class UploadedVideo(BaseModel, frozen=True):
    file_uri: str
    mime_type: str
    gemini_file_name: str  # opaque ID for `files.delete`


class CallScannerProviderInputs(BaseModel, frozen=True):
    team_id: int
    observation_id: UUID  # locates the ScannerLlmInputs blob in Redis AND the scanner_snapshot on the row
    # The rendered asset behind `file_uri`; its export context carries the map for converting cited moments.
    exported_asset_id: int
    file_uri: str
    mime_type: str
    # Experiment scanners only: scan-time context the workflow resolved before this call, injected
    # into the scanner's prompt (see `ExperimentScanner`). Both stay None for the other types.
    experiment_variant: str | None = None
    experiment_context: dict[str, Any] | None = None


class ScannerCallOutput(BaseModel, frozen=True):
    """Result of one `call_scanner_provider` invocation."""

    model_output: AnyScannerOutput
    # Extracted from the LLM response before `finalize` so per-type output mapping can't drop them.
    signals: list[SignalFinding] = Field(default_factory=list)
    # Video seconds the model picked for the thumbnail; None when it skipped the optional pick.
    thumbnail_video_s: int | None = None
    # Signal spans on the video clock, which `signals` no longer carries once they move to session time.
    signal_video_spans: list[tuple[int, int]] = Field(default_factory=list)


class CleanupGeminiFileInputs(BaseModel, frozen=True):
    gemini_file_name: str


class EmbedObservationInputs(BaseModel, frozen=True):
    """Input to the finalize delivery step that emits embedding requests for an observation's reasoning/summary."""

    team_id: int
    session_id: str
    observation_id: UUID
    scanner_id: UUID
    model_output: AnyScannerOutput


class EmitClassifierTagsInputs(BaseModel, frozen=True):
    """Input to the finalize delivery step that writes ai_tags_fixed/freeform via Kafka."""

    team_id: int
    session_id: str
    observation_id: UUID
    classifier_output: ClassifierOutput


class EmitObservationSignalInputs(BaseModel, frozen=True):
    """Input to the finalize signal step that emits the side-mission findings as PostHog Signals."""

    team_id: int
    observation_id: UUID
    exported_asset_id: int
    signals: list[SignalFinding]
    attempt_created_at: dt.datetime | None = None


class MarkObservationSucceededInputs(BaseModel, frozen=True):
    observation_id: UUID
    scanner_result: ScannerResult
    scanner_type: ScannerType
    attempt_created_at: dt.datetime | None = None


class ResolveExperimentVariantInputs(BaseModel, frozen=True):
    observation_id: UUID
    team_id: int
    session_id: str


class ResolveExperimentVariantOutput(BaseModel, frozen=True):
    """What the exposure data says about this session, for an experiment scanner's scan.

    `applicable=False` means the observation's snapshot watches no experiment, so the scan runs
    like a plain summarizer. An unexposed session never reaches this output: the activity raises
    `IneligibleSessionError` instead, before any model call.
    """

    applicable: bool = False
    experiment_variant: str | None = None
    session_duration_s: float | None = None
    # `ExperimentPromptContext` as a plain dict, the shape `experiment_step.jinja` renders.
    experiment_context: dict[str, Any] | None = None


class EmitObservationEventInputs(BaseModel, frozen=True):
    """Payload for the `$recording_observed` capture."""

    observation_id: UUID
    model_output: AnyScannerOutput


class PrepareObservationInputs(BaseModel, frozen=True):
    observation_id: UUID
    team_id: int
    session_id: str
    resolve_experiment: bool
    attempt_created_at: dt.datetime | None = None


class PrepareObservationOutput(BaseModel, frozen=True):
    asset: EnsureSessionAssetOutput
    experiment_resolution: ResolveExperimentVariantOutput | None = None


class FinalizeObservationInputs(BaseModel, frozen=True):
    team_id: int
    session_id: str
    scanner_id: UUID
    observation_id: UUID
    scanner_type: ScannerType
    exported_asset_id: int
    call_output: ScannerCallOutput
    experiment_resolution: ResolveExperimentVariantOutput | None = None
    gemini_file_name: str | None = None
    attempt_created_at: dt.datetime | None = None


def scanner_result(
    model_output: AnyScannerOutput,
    signal_summaries: list[EmittedSignal],
    experiment_resolution: ResolveExperimentVariantOutput | None,
) -> ScannerResult:
    return ScannerResult(
        model_output=model_output,
        signals_count=len(signal_summaries),
        signal_problem_types=[signal.problem_type for signal in signal_summaries],
        signal_summaries=signal_summaries,
        experiment_variant=experiment_resolution.experiment_variant if experiment_resolution is not None else None,
        session_duration_s=experiment_resolution.session_duration_s if experiment_resolution is not None else None,
    )
