"""Rate limits on requests for a metrics recalculation. ``admission`` calls them before it creates a run."""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from prometheus_client import Counter
from rest_framework.exceptions import Throttled

from products.experiments.backend.models.experiment import Experiment, ExperimentMetricsRecalculation
from products.experiments.backend.organization_flags import organization_flag_enabled

from . import runs

# rate limiting manual reloads (including agents).
MIN_USER_RECALCULATION_INTERVAL = timedelta(minutes=5)

RECALCULATION_RATE_LIMIT_FEATURE_FLAG = "experiment-metric-recalculation-rate-limit"

_RATE_LIMITED_TRIGGERS = frozenset(
    {
        ExperimentMetricsRecalculation.Trigger.MANUAL,
        ExperimentMetricsRecalculation.Trigger.AGENT_MCP,
        ExperimentMetricsRecalculation.Trigger.API,
        ExperimentMetricsRecalculation.Trigger.API_RETRY,
    }
)

# Token-authenticated clients also wait after a failed run, so a loop on metrics that keep failing cannot rerun
# their queries back to back. agent_mcp is included because the MCP user agent is client controlled. Web retries
# after a failure stay immediate.
_FAILED_RUN_RATE_LIMITED_TRIGGERS = frozenset(
    {
        ExperimentMetricsRecalculation.Trigger.AGENT_MCP,
        ExperimentMetricsRecalculation.Trigger.API,
        ExperimentMetricsRecalculation.Trigger.API_RETRY,
    }
)

# Counts user-driven POSTs that landed inside MIN_USER_RECALCULATION_INTERVAL and got the latest run back.
_recalculation_rate_limited_counter = Counter(
    "experiment_metrics_recalculation_rate_limited",
    "POST requests answered with 429 because a user-driven run was requested inside the refresh window.",
)


class RecalculationRateLimited(Throttled):
    """A user-driven trigger landed inside MIN_USER_RECALCULATION_INTERVAL. The API layer renders it as a 429
    with a Retry-After header, so a client or an agent knows when the next run is allowed."""

    # DRF sets this in Throttled.__init__ and its handler turns it into Retry-After; the stubs omit it.
    wait: float | None

    default_code = "recalculation_rate_limited"
    # DRF appends "Expected available in N seconds." to this, so the wait is not repeated here.
    default_detail = "Metrics were recalculated less than 5 minutes ago."


def _refresh_window_enforced(experiment: Experiment) -> bool:
    # Local development skips the window so a developer can reload at will. Tests keep it, because they assert it.
    if settings.DEBUG and not settings.TEST:
        return False
    return organization_flag_enabled(RECALCULATION_RATE_LIMIT_FEATURE_FLAG, str(experiment.team.organization_id))


def check_refresh_window(experiment: Experiment, trigger: str) -> None:
    """Raise ``RecalculationRateLimited`` when a rate-limited trigger lands inside
    ``MIN_USER_RECALCULATION_INTERVAL`` after the latest finished run of the experiment."""
    if trigger not in _RATE_LIMITED_TRIGGERS or not _refresh_window_enforced(experiment):
        return

    latest = runs.terminal_recalculations(experiment).order_by("-created_at").first()
    if (
        latest is not None
        and (
            latest.status == ExperimentMetricsRecalculation.Status.COMPLETED
            or trigger in _FAILED_RUN_RATE_LIMITED_TRIGGERS
        )
        and latest.trigger != ExperimentMetricsRecalculation.Trigger.TIMESERIES_SYNC
        and latest.completed_at is not None
        and latest.completed_at >= timezone.now() - MIN_USER_RECALCULATION_INTERVAL
    ):
        _recalculation_rate_limited_counter.inc()
        next_allowed_at = latest.completed_at + MIN_USER_RECALCULATION_INTERVAL
        raise RecalculationRateLimited(wait=(next_allowed_at - timezone.now()).total_seconds())
