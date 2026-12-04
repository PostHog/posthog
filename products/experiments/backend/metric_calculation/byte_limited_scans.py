"""The direct scans of a metric's query that reached the ClickHouse byte limit, kept so that later calculations of the
metric fail at once instead of reading the same events again.

A direct scan reads the events table instead of a precomputed table, for the exposures, the metric events, or both.
A calculation key fixes the start date, so the scan of a later window reads every byte that the scan of an earlier
window read, under the same `max_bytes_to_read` limit. After the scan of one window reached the limit, the scan of
every window that contains it reaches the limit too, but only after a long read. `ExperimentQueryRunner` stops such a
scan after its precompute builds and before the scan runs, so a metric whose precomputed data becomes ready reads that
data and recovers.

The read can get cheaper without a change to the key: a property gets materialized, the limit goes up, or data is
deleted. So an entry expires `BYTE_LIMITED_SCAN_MAX_AGE` after the failure, through its Redis TTL, and a scan that
completes removes the entries that it covers. The retry button of a failed recalculation (`manual_retry`) reads no
entries, so a person can ask for a new scan at any time.

The entries live in Redis. A lost entry costs one more scan, so a Redis error only logs.
"""

from datetime import datetime, timedelta

import structlog

from posthog.clickhouse.client.execute import kill_switch_overrides
from posthog.dataclasses import frozen
from posthog.redis import get_client

from products.experiments.backend.hogql_queries.error_handling import is_byte_limit_error

# A scan only reads more as its window grows, so a new scan before this age almost always fails again. After this age,
# one new scan checks whether a change outside the calculation key made the read fit. The retry button checks at once.
BYTE_LIMITED_SCAN_MAX_AGE = timedelta(days=7)

_KEY_PREFIX = "experiments:byte_limited_scan:v1"

logger = structlog.get_logger(__name__)


@frozen
class DirectScan:
    """The sides of a metric query that read the events table instead of a precomputed table."""

    exposures: bool
    metric_events: bool

    @property
    def reads_events(self) -> bool:
        return self.exposures or self.metric_events

    @property
    def label(self) -> str:
        sides = (("exposures", self.exposures), ("metric_events", self.metric_events))
        return "+".join(side for side, read in sides if read)

    def covers(self, other: "DirectScan") -> bool:
        """Whether this scan reads from the events table every side that `other` reads from it. A side reads more bytes
        from the events table than from its precomputed table, so over one window this scan reads at least the bytes
        that `other` reads."""
        return (self.exposures or not other.exposures) and (self.metric_events or not other.metric_events)


_DIRECT_SCANS = (
    DirectScan(exposures=True, metric_events=False),
    DirectScan(exposures=False, metric_events=True),
    DirectScan(exposures=True, metric_events=True),
)


def _parse_window(raw: bytes | str | None) -> datetime | None:
    if raw is None:
        return None
    try:
        return datetime.fromisoformat(raw.decode() if isinstance(raw, bytes) else raw)
    except (ValueError, UnicodeDecodeError):
        return None


@frozen
class ByteLimitedScanMemo:
    """The direct scans of one experiment's metric queries that reached the byte limit, by calculation key. The key
    hashes no experiment id, so two experiments can share a key and still read different events."""

    team_id: int
    experiment_id: int

    def known_scans(self, calculation_key: str, *, window: datetime) -> frozenset[DirectScan]:
        """The direct scans under this key that reached the byte limit within `BYTE_LIMITED_SCAN_MAX_AGE`, at a window
        that `window` contains. A query of `window` that covers one of them reaches the limit too."""
        return frozenset(
            scan for scan, failed_window in self._failed_windows(calculation_key).items() if failed_window <= window
        )

    def record_failure(
        self, calculation_key: str, *, window: datetime, scan: DirectScan | None, error: Exception
    ) -> None:
        """Remember `scan` when it reached the byte limit at `window`. `scan` is None when the runner sent no query,
        which includes a query that a known scan stopped, so a skipped scan never extends the life of its entry."""
        if not is_byte_limit_error(error) or scan is None or not scan.reads_events:
            return
        # The kill switch lowers the limit only for a while, so a scan that reached the lowered limit can fit later.
        if "max_bytes_to_read" in kill_switch_overrides(self.team_id):
            return
        try:
            get_client().set(self._key(calculation_key, scan), window.isoformat(), ex=BYTE_LIMITED_SCAN_MAX_AGE)
        except Exception:
            logger.warning("experiment_byte_limited_scan_write_failed", experiment_id=self.experiment_id, exc_info=True)
            return
        logger.info(
            "experiment_byte_limited_scan_recorded",
            experiment_id=self.experiment_id,
            calculation_key=calculation_key,
            direct_scan=scan.label,
            window=window.isoformat(),
        )

    def forget(self, calculation_key: str, *, window: datetime, scan: DirectScan | None) -> None:
        """Remove the failures that a completed scan of `window` disproves: the scan read at least their bytes and
        stayed under the limit."""
        if scan is None or not scan.reads_events:
            return
        disproved = [
            self._key(calculation_key, known)
            for known, failed_window in self._failed_windows(calculation_key).items()
            if scan.covers(known) and failed_window <= window
        ]
        if not disproved:
            return
        try:
            get_client().delete(*disproved)
        except Exception:
            logger.warning(
                "experiment_byte_limited_scan_delete_failed", experiment_id=self.experiment_id, exc_info=True
            )

    def _failed_windows(self, calculation_key: str) -> dict[DirectScan, datetime]:
        try:
            values = get_client().mget([self._key(calculation_key, scan) for scan in _DIRECT_SCANS])
        except Exception:
            logger.warning("experiment_byte_limited_scan_read_failed", experiment_id=self.experiment_id, exc_info=True)
            return {}
        windows = {scan: _parse_window(raw) for scan, raw in zip(_DIRECT_SCANS, values, strict=True)}
        return {scan: failed_window for scan, failed_window in windows.items() if failed_window is not None}

    def _key(self, calculation_key: str, scan: DirectScan) -> str:
        return f"{_KEY_PREFIX}:{self.experiment_id}:{calculation_key}:{scan.label}"
