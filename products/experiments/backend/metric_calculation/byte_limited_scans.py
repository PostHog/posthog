"""The direct scans of a metric's query that reached the ClickHouse byte limit, kept so that later calculations of the
metric fail at once instead of reading the same events again.

A direct scan reads the events table instead of a precomputed table, for the exposures, the metric events, or both.
An entry is keyed by the newest version of the calculation key of the metric's config, also when the caller files its
results under key version 1. Version 1 leaves out settings that change the read, such as the CUPED lookback, so under
it a metric would stay blocked after a change that makes its read smaller. The newest version hashes every setting of
the config, and it fixes the start date. So the scan of a later window under the same key reads every byte that the
scan of an earlier window read, under the same `max_bytes_to_read` limit. After the scan of one window reached the
limit, the scan of every window that contains it reaches the limit too, but only after a long read.
`ExperimentQueryRunner` stops such a scan after its precompute builds and before the scan runs, so a metric whose
precomputed data becomes ready reads that data and recovers.

The read can get cheaper without a change to the key: a property gets materialized, the limit goes up, or data is
deleted. So an entry expires `BYTE_LIMITED_SCAN_MAX_AGE` after the failure, through its Redis TTL, and a scan that
completes removes the entries that it covers. The retry button of a failed recalculation (`manual_retry`) reads no
entries, so a person can ask for a new scan at any time.

The entries live in Redis. A lost entry costs one more scan, so a Redis error only logs.
"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import structlog
from pydantic import BaseModel

from posthog.clickhouse.client.execute import kill_switch_overrides
from posthog.dataclasses import frozen
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.redis import get_client

from products.experiments.backend.hogql_queries.error_handling import is_byte_limit_error
from products.experiments.backend.metric_calculation.config import CALCULATION_KEY_VERSION, MetricCalculationConfig

if TYPE_CHECKING:
    from products.experiments.backend.hogql_queries.experiment_query_runner import ExperimentQueryRunner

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


def _parse_window(raw: bytes | None) -> datetime | None:
    if raw is None:
        return None
    try:
        return datetime.fromisoformat(raw.decode())
    except ValueError:
        return None


def _config_key(calculation_config: MetricCalculationConfig) -> str:
    return calculation_config.key_for_version(CALCULATION_KEY_VERSION)


@frozen
class ByteLimitedScanMemo:
    """The direct scans of one experiment's metric queries that reached the byte limit, by calculation config. The
    key of a config hashes no experiment id, so two experiments can share it and still read different events."""

    team_id: int
    experiment_id: int

    def run_query(
        self,
        runner: "ExperimentQueryRunner",
        calculation_config: MetricCalculationConfig,
        *,
        window: datetime,
        read_entries: bool = True,
    ) -> BaseModel:
        """Run the query of `runner` at `window`. With `read_entries`, the runner fails at once when its query covers a
        scan that reached the byte limit under this config at a window that `window` contains. A scan that reaches the
        limit makes an entry, and a scan that completes removes the entries that it covers."""
        config_key = _config_key(calculation_config)
        if read_entries:
            runner.byte_limited_scans = frozenset(self._failed_scans(config_key, window=window))
        byte_limit_lowered_before_run = self._byte_limit_lowered()
        try:
            result = runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        except Exception as error:
            if is_byte_limit_error(error):
                self._record_failure(
                    config_key,
                    window=window,
                    scan=runner.direct_scan,
                    byte_limit_lowered_before_run=byte_limit_lowered_before_run,
                )
            raise
        self._forget(config_key, window=window, scan=runner.direct_scan)
        return result

    def _byte_limit_lowered(self) -> bool:
        return "max_bytes_to_read" in kill_switch_overrides(self.team_id)

    def _record_failure(
        self, config_key: str, *, window: datetime, scan: DirectScan | None, byte_limit_lowered_before_run: bool
    ) -> None:
        """Remember `scan` as a scan that reached the byte limit at `window`. `scan` is None when the runner sent no
        query, which includes a query that a known scan stopped, so a skipped scan never extends the life of its
        entry."""
        if scan is None or not scan.reads_events:
            return
        # The kill switch lowers the limit only for a while, so a scan that reached the lowered limit can fit later.
        # The query read under the limit at the time it was sent, which is between the check before the run and this
        # check. So a lowered limit at either check makes no entry. A kill switch that turns on and off again between
        # the two checks stays unseen.
        if byte_limit_lowered_before_run or self._byte_limit_lowered():
            return
        try:
            get_client().set(self._key(config_key, scan), window.isoformat(), ex=BYTE_LIMITED_SCAN_MAX_AGE)
        except Exception:
            logger.warning("experiment_byte_limited_scan_write_failed", experiment_id=self.experiment_id, exc_info=True)
            return
        logger.info(
            "experiment_byte_limited_scan_recorded",
            experiment_id=self.experiment_id,
            calculation_key=config_key,
            direct_scan=scan.label,
            window=window.isoformat(),
        )

    def _forget(self, config_key: str, *, window: datetime, scan: DirectScan | None) -> None:
        """Remove the failures that a completed scan of `window` disproves: the scan read at least their bytes and
        stayed under the limit."""
        if scan is None or not scan.reads_events:
            return
        disproved = [
            self._key(config_key, known)
            for known in self._failed_scans(config_key, window=window)
            if scan.covers(known)
        ]
        if not disproved:
            return
        try:
            get_client().delete(*disproved)
        except Exception:
            logger.warning(
                "experiment_byte_limited_scan_delete_failed", experiment_id=self.experiment_id, exc_info=True
            )

    def _failed_scans(self, config_key: str, *, window: datetime) -> list[DirectScan]:
        """The direct scans under this config that reached the byte limit within `BYTE_LIMITED_SCAN_MAX_AGE`, at a
        window that `window` contains. A query of `window` that covers one of them reaches the limit too."""
        try:
            values = get_client().mget([self._key(config_key, scan) for scan in _DIRECT_SCANS])
        except Exception:
            logger.warning("experiment_byte_limited_scan_read_failed", experiment_id=self.experiment_id, exc_info=True)
            return []
        return [
            scan
            for scan, raw in zip(_DIRECT_SCANS, values, strict=True)
            if (failed_window := _parse_window(raw)) is not None and failed_window <= window
        ]

    def _key(self, config_key: str, scan: DirectScan) -> str:
        return f"{_KEY_PREFIX}:{self.experiment_id}:{config_key}:{scan.label}"
