"""Read-only check that the sweep-state table matches the scanner columns it copies, run from a shell before readers switch."""

from django.db import connection

from products.replay_vision.backend.models.replay_scanner_sweep_state import SWEEP_STATE_FIELDS

_MISSING = """
    SELECT count(*)
    FROM replay_vision_replayscanner AS scanner
    LEFT JOIN replay_vision_replayscannersweepstate AS state ON state.scanner_id = scanner.id
    WHERE state.scanner_id IS NULL
"""

_DIFFERING = """
    SELECT count(*)
    FROM replay_vision_replayscanner AS scanner
    JOIN replay_vision_replayscannersweepstate AS state ON state.scanner_id = scanner.id
    WHERE scanner.{field} IS DISTINCT FROM state.{field}
"""


def sweep_state_drift() -> dict[str, int]:
    """Scanners with no sweep-state row under `missing`, then each column that differs with how many rows; empty when in sync."""
    drift: dict[str, int] = {}
    with connection.cursor() as cursor:
        cursor.execute(_MISSING)
        if missing := cursor.fetchone()[0]:
            drift["missing"] = missing
        for field in SWEEP_STATE_FIELDS:
            cursor.execute(_DIFFERING.format(field=field))
            if differing := cursor.fetchone()[0]:
                drift[field] = differing
    return drift
