from datetime import datetime, timedelta
from typing import Optional

from posthog.query_cache.failures import FailureKind, QueryFailureCache, QueryFailureRecord, WarmingQueryFailureCache

from products.experiments.backend.hogql_queries.base_query_utils import analysis_window_end

# Longer than a day, so that the daily timeseries job and the scheduled recalculation do not pay a full read every day
# to reach the same byte limit again.
BYTE_LIMIT_FAILURE_BACKOFF = timedelta(days=7)


class ExperimentQueryFailureCache(QueryFailureCache):
    """Refuse a run for BYTE_LIMIT_FAILURE_BACKOFF after the last byte-limit failure of a window it contains.

    An experiment's window has a fixed start and an end that only grows, so a scan that went over the byte limit goes
    over it again on every later run of a window that contains the failed window. The cache key leaves out the window
    end of a running experiment, so the run of a smaller window shares the record, and it gets the core wait because
    it can fit under the limit.

    Other failure kinds keep the core policy, because a longer record life would let timeouts days apart reach the
    open threshold of the timeout kind. Like WarmingQueryFailureCache, this overrides retry_after() and not the stored
    deadline, so each run reads the shared record under its own rule.
    """

    def __init__(self, cache_key: str, *, window_end: datetime, end_date: Optional[datetime]) -> None:
        super().__init__(cache_key, read_until=window_end)
        self._window_end = window_end
        self._end_date = end_date

    def record_ttl(self, kind: FailureKind) -> timedelta:
        ttl = super().record_ttl(kind)
        return max(ttl, BYTE_LIMIT_FAILURE_BACKOFF) if kind == "too_many_bytes" else ttl

    def retry_after(self, record: QueryFailureRecord) -> Optional[datetime]:
        if record.kind == "too_many_bytes" and self._contains_failed_window(record):
            return record.last_failed_at + BYTE_LIMIT_FAILURE_BACKOFF
        return super().retry_after(record)

    def _contains_failed_window(self, record: QueryFailureRecord) -> bool:
        # A record written before read_until existed does not store the failed window. That window ended at or before
        # the time of the failure and the end date, so the earlier of the two bounds it from above. The bound can only
        # give a run the shorter core wait, never refuse a run that could fit.
        failed_window_end = (
            record.read_until
            if record.read_until is not None
            else analysis_window_end(self._end_date, record.last_failed_at)
        )
        return failed_window_end <= self._window_end


class ExperimentWarmingQueryFailureCache(ExperimentQueryFailureCache, WarmingQueryFailureCache):
    """The warming wait for every failure kind except the byte limit, which keeps the experiment wait."""
