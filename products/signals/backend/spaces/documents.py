"""A space's documents: its context document, what its scouts remember, and its specs."""

from __future__ import annotations

from uuid import UUID

from posthog.models import User
from posthog.paging import Page, PageRequest

from products.signals.backend.spaces.contracts import MemoryEntry, SpaceContext, Spec, SpecChanges
from products.signals.backend.spaces.models import SignalSpace

MAX_CONTEXT_BYTES = 100_000


def get_context(space: SignalSpace) -> SpaceContext:
    """The space's context document as markdown, with the version a write must name."""
    raise NotImplementedError


def replace_context(space: SignalSpace, *, markdown: str, base_version: int, user: User | None) -> SpaceContext:
    """Replace the context document. Raises `ContextConflict` when it changed after `base_version`."""
    raise NotImplementedError


def list_memory(space: SignalSpace, page: PageRequest) -> Page[MemoryEntry]:
    """The scratchpad entries that runs of the space's scouts wrote, newest first."""
    raise NotImplementedError


def list_specs(space: SignalSpace, page: PageRequest, *, state: str | None = None) -> Page[Spec]:
    """The space's specs without their bodies, newest first, narrowed to one state when given."""
    raise NotImplementedError


def get_spec(space: SignalSpace, spec_id: UUID) -> Spec:
    """One spec with its body. Raises `SignalSpaceSpec.DoesNotExist`."""
    raise NotImplementedError


def create_spec(
    space: SignalSpace,
    *,
    title: str,
    body_markdown: str,
    evidence_report_ids: list[UUID],
    report_team_id: int,
    owner_id: int | None = None,
    created_by: User | None = None,
    proposed_by_scout: str | None = None,
) -> Spec:
    """Create a spec and its notebook. A scout's spec starts as proposed, and a person's as a draft."""
    raise NotImplementedError


def update_spec(
    space: SignalSpace,
    spec_id: UUID,
    changes: SpecChanges,
    *,
    report_team_id: int,
    user: User | None,
) -> Spec:
    """Apply `changes` to a spec.

    Raises `SignalSpaceSpec.DoesNotExist`, `SpecConflict` when the body changed after
    `changes.base_version`, and `InvalidSpecTransition` when the state move is not allowed.
    """
    raise NotImplementedError


def delete_spec(space: SignalSpace, spec_id: UUID) -> None:
    """Delete a spec and its notebook. Raises `SignalSpaceSpec.DoesNotExist`."""
    raise NotImplementedError
