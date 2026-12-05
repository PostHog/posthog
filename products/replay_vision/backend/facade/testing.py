"""Fixture helpers for tests outside replay vision that need scanner rows."""

from datetime import datetime
from typing import Any
from uuid import UUID

from posthog.models import Team

from products.replay_vision.backend.models.replay_scanner_sweep_state import ReplayScannerSweepState
from products.replay_vision.backend.tests import helpers

__all__ = ["create_experiment", "create_scanner", "sweep_state_stored_under_team"]


def create_scanner(
    *,
    team: Team,
    name: str = "scanner",
    scanner_type: str = "monitor",
    scanner_config: dict[str, Any] | None = None,
    model: str = "gemini-3.8-flash",
    enabled: bool = True,
    emits_signals: bool = False,
    inline_key: str | None = None,
    created_by_id: int | None = None,
    estimated_monthly_observations: int | None = None,
    last_swept_at: datetime | None = None,
) -> UUID:
    """A saved scanner, or an inline one when `inline_key` is set, with the given sweep-state values."""
    overrides: dict[str, Any] = {
        "name": name,
        "scanner_type": scanner_type,
        "scanner_config": {"prompt": "p"} if scanner_config is None else scanner_config,
        "model": model,
        "enabled": enabled,
        "emits_signals": emits_signals,
        "created_by_id": created_by_id,
    }
    if inline_key is not None:
        overrides.update(origin="inline", inline_key=inline_key)
    if estimated_monthly_observations is not None:
        overrides["estimated_monthly_observations"] = estimated_monthly_observations
    if last_swept_at is not None:
        overrides["last_swept_at"] = last_swept_at
    return helpers.make_scanner(team, **overrides).id


def sweep_state_stored_under_team(scanner_id: UUID, *, team_id: int) -> bool:
    return ReplayScannerSweepState.objects.unscoped().filter(pk=scanner_id, team_id=team_id).exists()


def create_experiment(*, team: Team, flag_key: str) -> int:
    """An experiment, with its own feature flag, that an experiment scanner can target."""
    return helpers.create_experiment(team, flag_key).id
