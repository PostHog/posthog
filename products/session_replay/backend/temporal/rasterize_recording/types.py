import hashlib
import contextlib
from typing import Any

from pydantic import ValidationError

from products.session_replay.backend.facade.contracts import (
    FINGERPRINT_EXCLUDE,
    NavigationChange,
    RasterizationActivityInput,
)


def navigation_from_export_context(export_context: dict[str, Any] | None) -> list[NavigationChange]:
    changes: list[NavigationChange] = []
    for raw in (export_context or {}).get("navigation") or []:
        # The timeline is optional context, so a malformed entry is dropped rather than failing the read.
        with contextlib.suppress(ValidationError):
            changes.append(NavigationChange.model_validate(raw))
    return changes


# Bump when the renderer draws the same inputs differently, so videos cached from the old renderer are not reused.
_RENDERER_VERSION = 2


def compute_params_fingerprint(activity_input: "RasterizationActivityInput") -> str:
    payload = f"v{_RENDERER_VERSION}:" + activity_input.model_dump_json(exclude=FINGERPRINT_EXCLUDE)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]
