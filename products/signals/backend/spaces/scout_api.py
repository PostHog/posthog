"""What a scout run may read and write in the space its scout runs in.

Every function takes the run that the caller's token belongs to. The space comes from the run's
scout, never from the request, so a scout reaches its own space only. Each function raises
`NoSpace` when the scout is in no space.
"""

from __future__ import annotations

from uuid import UUID

from products.signals.backend.models import SignalScoutRun
from products.signals.backend.spaces.contracts import GoalDraft, ScoutSpace, SpaceContext, Spec


def get_run_space(run: SignalScoutRun) -> ScoutSpace:
    """The run's space, with the whole context document."""
    raise NotImplementedError


def update_run_space(
    run: SignalScoutRun, *, description: str | None = None, goals: list[GoalDraft] | None = None
) -> ScoutSpace:
    """Change the description, replace the goals, or both."""
    raise NotImplementedError


def replace_run_space_context(run: SignalScoutRun, *, markdown: str, base_version: int) -> SpaceContext:
    """Replace the context document. Raises `ContextConflict` when it changed after `base_version`."""
    raise NotImplementedError


def add_run_space_reports(run: SignalScoutRun, *, report_ids: list[UUID]) -> ScoutSpace:
    """File these reports of the run's project into the space."""
    raise NotImplementedError


def propose_run_space_spec(
    run: SignalScoutRun, *, title: str, body_markdown: str, evidence_report_ids: list[UUID]
) -> Spec:
    """Create a spec in the proposed state, for a person to accept or dismiss."""
    raise NotImplementedError


def update_run_space_spec(
    run: SignalScoutRun,
    spec_id: UUID,
    *,
    body_markdown: str | None = None,
    base_version: int | None = None,
    evidence_report_ids: list[UUID] | None = None,
) -> Spec:
    """Change a spec's body or evidence. A scout never changes a spec's state."""
    raise NotImplementedError
