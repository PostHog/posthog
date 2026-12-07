"""Scanner factory keyed off `ReplayScanner.scanner_type`, raising temporalio `ApplicationError` on an invalid config."""

from typing import Any

from pydantic import ValidationError
from temporalio.exceptions import ApplicationError

from products.replay_vision.backend.core.scanners import AnyScanner, validate_scanner_config
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerType
from products.replay_vision.backend.temporal.types import ScannerSnapshot


def _build_scanner(*, scanner_config: Any, scanner_type: ScannerType, emits_signals: bool, source: str) -> AnyScanner:
    try:
        return validate_scanner_config(
            scanner_config=scanner_config, scanner_type=scanner_type, emits_signals=emits_signals
        )
    except (ValueError, ValidationError) as exc:
        raise ApplicationError(f"{source}.scanner_config is invalid: {exc}", non_retryable=True) from exc


def scanner_from_db(replay_scanner: ReplayScanner) -> AnyScanner:
    """Build a concrete `BaseScanner` from the live `ReplayScanner` row."""
    return _build_scanner(
        scanner_config=replay_scanner.scanner_config,
        scanner_type=ScannerType(replay_scanner.scanner_type),
        emits_signals=replay_scanner.emits_signals,
        source="ReplayScanner",
    )


def scanner_from_snapshot(snapshot: ScannerSnapshot) -> AnyScanner:
    """Build a concrete `BaseScanner` from a `ScannerSnapshot` blob."""
    return _build_scanner(
        scanner_config=snapshot.scanner_config,
        scanner_type=snapshot.scanner_type,
        emits_signals=snapshot.emits_signals,
        source="ScannerSnapshot",
    )
