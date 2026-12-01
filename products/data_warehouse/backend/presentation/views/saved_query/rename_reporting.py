"""What a rename request reports to product analytics: the outcome of each request, and its properties."""

import uuid
from typing import Any, Literal

from django.http import Http404

from rest_framework import exceptions

from posthog.dataclasses import frozen

from products.data_modeling.backend.facade.api import (
    ModelRenameBlockedError,
    ModelRenamePlan,
    ModelRenamePlanStaleError,
    ModelRenameRefusedError,
    ModelRenameTooLargeError,
)
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery

RENAME_EVENT = "view rename requested"

RenameStage = Literal["plan", "apply"]
RenameOutcome = Literal["ok", "stale", "blocked", "refused", "forbidden", "too_large", "not_found", "invalid"]

_DOMAIN_ERRORS = (
    ModelRenameBlockedError,
    ModelRenamePlanStaleError,
    ModelRenameRefusedError,
    DataWarehouseSavedQuery.DoesNotExist,
)


def route_saved_query_id(value: object) -> uuid.UUID | None:
    """The id from the URL when it is a UUID. Any other string is caller input and is never reported."""
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _domain_error(error: Exception) -> Exception:
    # The actions turn a domain error into a DRF error inside the `except` block, so Python keeps the
    # domain error as `__context__`. It says more than the DRF error, such as `too_large` against `invalid`.
    context = error.__context__
    return context if isinstance(context, _DOMAIN_ERRORS) else error


def rename_outcome(error: Exception | None, plan: ModelRenamePlan | None) -> RenameOutcome | None:
    """The outcome of a rename request, or None for an error that is not an expected refusal."""
    if error is None:
        return "blocked" if plan is not None and plan.blocked else "ok"
    error = _domain_error(error)
    # Before ModelRenameRefusedError, which it subclasses.
    if isinstance(error, ModelRenameTooLargeError):
        return "too_large"
    if isinstance(error, ModelRenameRefusedError):
        return "refused"
    if isinstance(error, ModelRenameBlockedError):
        return "blocked"
    if isinstance(error, ModelRenamePlanStaleError):
        return "stale"
    if isinstance(error, exceptions.PermissionDenied):
        return "forbidden"
    if isinstance(error, DataWarehouseSavedQuery.DoesNotExist | Http404 | exceptions.NotFound):
        return "not_found"
    if isinstance(error, exceptions.ValidationError | exceptions.ParseError):
        return "invalid"
    return None


@frozen(frozen=False)
class RenameReport:
    """What one rename request knows about itself while it runs. The viewset fills it in."""

    stage: RenameStage
    saved_query_id: uuid.UUID | None
    plan: ModelRenamePlan | None = None
    duration_ms: int | None = None

    def properties(self, error: Exception | None) -> dict[str, Any] | None:
        """The event properties, or None when the request did not end in an expected outcome."""
        plan = error.plan if isinstance(error, ModelRenameBlockedError) else self.plan
        outcome = rename_outcome(error, plan)
        if outcome is None:
            return None
        # Never include a model name or SQL: both are customer-authored content.
        properties: dict[str, Any] = {"stage": self.stage, "outcome": outcome}
        if self.saved_query_id is not None:
            properties["saved_query_id"] = str(self.saved_query_id)
        if self.duration_ms is not None:
            properties["duration_ms"] = self.duration_ms
        if plan is not None:
            properties["dependents_count"] = len(plan.rewrites)
            properties["blocked_count"] = len(plan.blocked)
            properties["joins_count"] = len(plan.joins)
        return properties
