"""The drafted scanner a goal produces, its limits, and the errors drafting raises."""

from dataclasses import dataclass
from typing import Any

_MAX_NAME_LENGTH = 255  # ReplayScanner.name column length

_MAX_DESCRIPTION_LENGTH = 1_000

_MAX_RATIONALE_LENGTH = 500

_MAX_DRAFT_TAGS = 12


class DraftError(Exception):
    """Raised when the model call fails or returns nothing usable.

    `reason` is a stable slug carried into telemetry. The user-facing 503 is deliberately generic,
    so it is the only thing that tells a provider outage apart from a draft the model got wrong.
    """

    def __init__(self, reason: str = "unknown", detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class UnwatchableExperimentError(Exception):
    """The experiment a draft was asked to watch is one a scan cannot watch: never launched, deleted,
    group-aggregated, or without variants."""


class UnknownExperimentVariantError(Exception):
    """A variant the person picked is not one the experiment defines, so the exposure read would refuse it."""

    def __init__(self, variant: str) -> None:
        super().__init__(variant)
        self.variant = variant


class UnrepresentableChosenScopeError(Exception):
    """The experiment the person chose cannot be stored as a scope.

    Only for a chosen experiment. The filter gave up its exposure clause on the way in, so dropping
    the scope too would leave nothing holding the scan to that experiment, and the draft would watch
    more than the person asked for. An experiment the model guessed widens instead, which is why
    this is raised at the call site rather than inside `_drafted_scope`.
    """

    def __init__(self, experiment_name: str, reason: str) -> None:
        super().__init__(experiment_name)
        self.experiment_name = experiment_name
        # Which of the guard's rules refused the scope, so the error can name a cause the person
        # can act on: picking fewer variants does not fix a key the serializer would trim.
        self.reason = reason


@dataclass(frozen=True, kw_only=True)
class ScannerDraft:
    """A normalized draft ready to seed the creation wizard's form."""

    name: str
    description: str
    scanner_type: str
    scanner_config: dict[str, Any]
    rationale: str
    query: dict[str, Any] | None
    # The random rate solved from the stated budget and the resulting monthly projection; None when
    # the costing estimate failed, so the wizard keeps its defaults.
    sampling_rate: float | None = None
    estimated_monthly_observations: int | None = None
    # The observation model the draft chose, and the monthly credit cap set to the stated budget so a
    # mis-estimate cannot overspend it. A free-only draft has no cap, because the free credits bound it.
    model: str | None = None
    credit_limit: int | None = None
    free_only: bool = False
    query_additions: dict[str, Any] | None = None
    narrowing_refusal: str | None = None
    # The experiment the draft watches, as a `scope`. Only set with `vision-scanner-scope` on; a
    # draft for an unflagged team still carries its experiment in the experiment type's config.
    scope: dict[str, Any] | None = None


def _rationale_with_note(rationale: str, note: str) -> str:
    """Trims the model's own text rather than the note, so the note cannot be cut in half by the cap."""
    return f"{rationale[: _MAX_RATIONALE_LENGTH - len(note) - 1].strip()} {note}".strip()
