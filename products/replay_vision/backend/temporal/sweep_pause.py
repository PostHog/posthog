import datetime as dt

from products.replay_vision.backend.models.replay_scanner import (
    ReplayScanner,
    SweepPauseReason,
    skipped_window_watermarks,
)
from products.replay_vision.backend.models.replay_scanner_sweep_state import (
    ReplayScannerSweepState,
    update_sweep_state_if_scanners_match,
)
from products.replay_vision.backend.temporal.metrics import record_sweep_outcome

# A credit-limit pause must not bill what was recorded while the scanner could not pay, so the first sweep after
# it starts from now. An experiment pause moved the watermark when it paused, so its resume sweeps the time since,
# which includes any time after a relaunch.
_SKIPS_PAUSED_WINDOW = frozenset({SweepPauseReason.CREDIT_LIMIT})


def pause_sweep(scanner: ReplayScanner, reason: SweepPauseReason, until: dt.datetime) -> None:
    """Have the reconciler remove the scanner's schedule until `until`, or until the scanner is saved."""
    # Matched on `updated_at`, so an edit saved since this tick loaded the scanner keeps the sweep running.
    paused = update_sweep_state_if_scanners_match(
        ReplayScanner.objects.filter(pk=scanner.pk, updated_at=scanner.updated_at),
        sweep_paused_until=until,
        sweep_pause_reason=reason,
    )
    if paused:
        record_sweep_outcome(f"paused_{reason}")


def resume_after_pause(scanner: ReplayScanner) -> None:
    """Settle the first sweep after a pause. Updates `scanner` in place so the caller sweeps from the result."""
    state = scanner.sweep_state
    if not state.sweep_pause_reason:
        return
    # A tick can still fire in the minute before the reconciler removes a new pause's schedule. That tick
    # must not settle the pause, or the real resume would no longer know to skip the paused window.
    if state.sweep_paused_until is not None and state.sweep_paused_until > dt.datetime.now(dt.UTC):
        return
    updates: dict[str, object] = {"sweep_pause_reason": ""}
    if state.sweep_pause_reason in _SKIPS_PAUSED_WINDOW:
        updates |= skipped_window_watermarks()
    ReplayScannerSweepState.objects.unscoped().filter(pk=scanner.pk).update(**updates)
    for field, value in updates.items():
        setattr(state, field, value)
