"""How one session's scan started, as the API reports it and as an observation request stores it."""

from collections import Counter
from typing import Any

from django.db import models

from posthog.dataclasses import frozen


class ScanOutcome(models.TextChoices):
    # Stored on every observation request, so a value that is renamed or removed breaks reading the old rows.
    STARTED = "started", "Started"
    ALREADY_RUNNING = "already_running", "Already running"
    ALREADY_SCANNED = "already_scanned", "Already scanned"
    SKIPPED_LIMIT = "skipped_limit", "Skipped, in-flight limit reached"
    SKIPPED_QUOTA = "skipped_quota", "Skipped, the org's credit quota for this period was reached"
    SKIPPED_SCANNER_LIMIT = "skipped_scanner_limit", "Skipped, scanner's own credit limit reached"
    FAILED = "failed", "Failed to start"


# Outcomes that put a workflow behind the session, so an observation row is expected for it.
OBSERVED_OUTCOMES = frozenset({ScanOutcome.STARTED, ScanOutcome.ALREADY_RUNNING, ScanOutcome.ALREADY_SCANNED})


@frozen
class SessionScan:
    session_id: str
    scan_outcome: ScanOutcome

    def as_stored(self) -> dict[str, str]:
        return {"session_id": self.session_id, "scan_outcome": self.scan_outcome.value}

    @classmethod
    def from_stored(cls, stored: dict[str, Any]) -> "SessionScan":
        return cls(session_id=stored["session_id"], scan_outcome=ScanOutcome(stored["scan_outcome"]))


def scan_outcome_counts(results: list[SessionScan]) -> dict[str, int]:
    """Per-outcome counts for one batch, shaped as analytics properties.

    A batch reports how many sessions it asked for and how many started, which says how many produced
    nothing but never why. A reused answer costs nothing and is a cache hit; a quota skip is a customer
    hitting a wall. Those need opposite responses and are indistinguishable today. The counts sum to the
    number of sessions requested, and every outcome is listed so a zero is a measured zero.
    """
    counts = Counter(result.scan_outcome for result in results)
    return {f"outcome_{outcome.value}": counts[outcome] for outcome in ScanOutcome}
