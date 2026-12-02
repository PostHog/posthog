import hashlib
import contextlib
from typing import Any

from pydantic import BaseModel, ValidationError, model_validator

from products.session_replay.backend.facade.contracts import (
    FINGERPRINT_EXCLUDE,
    NavigationChange,
    RasterizationActivityInput,
    RasterizationActivityOutput,
)


def navigation_from_export_context(export_context: dict[str, Any] | None) -> list[NavigationChange]:
    changes: list[NavigationChange] = []
    for raw in (export_context or {}).get("navigation") or []:
        # The timeline is optional context, so a malformed entry is dropped rather than failing the read.
        with contextlib.suppress(ValidationError):
            changes.append(NavigationChange.model_validate(raw))
    return changes


class FinalizeRasterizationInput(BaseModel, frozen=True):
    exported_asset_id: int
    result: RasterizationActivityOutput
    render_fingerprint: str


class RecordRasterizationFailureInput(BaseModel, frozen=True):
    """The renderer's own error code and message, resolved in the workflow before the activity runs.

    The code is the rasterizer's `RasterizationErrorCode`, which Temporal carries as the failure
    type. Without persisting it the reason lives only in workflow history, where neither the user nor
    a failure-rate breakdown can reach it.
    """

    exported_asset_id: int
    error_code: str
    error_message: str


# Bump when the renderer draws the same inputs differently, so videos cached from the old renderer are not reused.
_RENDERER_VERSION = 2


def compute_params_fingerprint(activity_input: "RasterizationActivityInput") -> str:
    payload = f"v{_RENDERER_VERSION}:" + activity_input.model_dump_json(exclude=FINGERPRINT_EXCLUDE)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


class BuildRasterizationResult(BaseModel, frozen=True):
    activity_input: RasterizationActivityInput | None = None
    cached_output: RasterizationActivityOutput | None = None
    render_fingerprint: str

    @model_validator(mode="after")
    def _exactly_one(self) -> "BuildRasterizationResult":
        if (self.activity_input is None) == (self.cached_output is None):
            raise ValueError("Exactly one of activity_input/cached_output must be set")
        return self
