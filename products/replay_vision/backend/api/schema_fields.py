"""JSON fields whose OpenAPI shape comes from the scanner schemas, so the generated types carry the real structure."""

from drf_spectacular.utils import extend_schema_field
from pydantic import BaseModel, ConfigDict, Field, RootModel
from rest_framework import serializers

from products.replay_vision.backend.core.scanners.summarizer import SummaryLength
from products.replay_vision.backend.scanner_config import MAX_PROMPT_LENGTH, MAX_TAG_LENGTH, MAX_TAGS
from products.replay_vision.backend.temporal.types import AnyScannerOutput


class ScannerModelOutput(RootModel[AnyScannerOutput]):
    pass


@extend_schema_field(ScannerModelOutput)  # type: ignore[arg-type]  # Supported by the Pydantic schema extension.
class ScannerModelOutputField(serializers.JSONField):
    """The validated output an observation stored, one shape per `scanner_type`."""


# Mirrors `core/scanners/` by hand, whose models hide `start_on_launch`; `scanner_config_error` stays the gate.
class _ScannerConfigSchema(BaseModel):
    # `scanner_config_error` rejects unknown keys, so the schema says so too.
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(max_length=MAX_PROMPT_LENGTH, description="What the scanner looks for, in plain language.")


class MonitorScannerConfig(_ScannerConfigSchema):
    """`monitor`: an open-ended observation against the prompt."""

    allow_inconclusive: bool = Field(
        default=False, description="Let the model answer `inconclusive` when the session can't settle the question."
    )


class ClassifierScannerConfig(_ScannerConfigSchema):
    """`classifier`: tags each session from a fixed set of categories."""

    tags: list[str] = Field(
        min_length=1,
        max_length=MAX_TAGS,
        description=f"The categories to pick from, unique after slugifying, each at most {MAX_TAG_LENGTH} characters.",
    )
    multi_label: bool = Field(default=True, description="Allow more than one category per session.")
    allow_freeform_tags: bool = Field(
        default=False, description="Let the model add its own tags alongside the fixed categories."
    )


class ScorerScale(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min: float = Field(description="Lowest score; must be below `max`.")
    max: float = Field(description="Highest score.")
    label: str | None = Field(default=None, description="What the score measures, e.g. `buying intent`.")


class ScorerScannerConfig(_ScannerConfigSchema):
    """`scorer`: scores each session on a numeric scale."""

    scale: ScorerScale = Field(description="The range scores fall in.")


class SummarizerScannerConfig(_ScannerConfigSchema):
    """`summarizer`: a free-text summary of each session."""

    length: SummaryLength = Field(default="medium", description="How long the summary runs.")


class ExperimentScannerConfig(_ScannerConfigSchema):
    """`experiment`: summarizes how each watched variant of an experiment is experienced."""

    length: SummaryLength = Field(default="medium", description="How long each summary runs.")
    experiment_id: int | None = Field(
        default=None,
        ge=1,
        description="The experiment the scanner watches. Omitted when you can't view the experiment.",
    )
    variants: list[str] | None = Field(
        default=None, min_length=1, description="Variant keys to watch; null watches every variant."
    )
    balance_variants: bool = Field(
        default=True, description="Sample each watched variant about evenly instead of in proportion to its rollout."
    )
    start_on_launch: bool = Field(
        default=False, description="Save disabled on a draft experiment and turn on when it launches."
    )


# Required fields first, so a client that tries each variant in order lands on the right one.
class AnyScannerConfig(
    RootModel[
        ExperimentScannerConfig
        | ScorerScannerConfig
        | ClassifierScannerConfig
        | SummarizerScannerConfig
        | MonitorScannerConfig
    ]
):
    pass


@extend_schema_field(AnyScannerConfig)  # type: ignore[arg-type]  # Supported by the Pydantic schema extension.
class ScannerConfigField(serializers.JSONField):
    """A scanner's type-specific configuration, one shape per `scanner_type`."""
