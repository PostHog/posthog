"""Rate limits on requests for a metrics recalculation. ``admission`` calls them before it creates a run."""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from prometheus_client import Counter
from rest_framework.exceptions import Throttled

from posthog.redis import get_client
from posthog.token_bucket import BucketUnavailable, Budget, consume, refund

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

# One budget per organization for token clients, because their bursts spread across many experiments and the
# per-experiment window never sees them. The burst covers the busiest hour of most organizations.
ORGANIZATION_RECALCULATION_BUDGET = Budget(burst=10, per_hour=20)

# Admission spends the token while it holds the experiment row lock. The default Redis timeout would keep that lock,
# and every request waiting on it, through a Redis that accepts connections but does not answer.
_BUDGET_REDIS_TIMEOUT_SECONDS = 0.5

_ORGANIZATION_BUDGET_TRIGGERS = frozenset(
    {
        ExperimentMetricsRecalculation.Trigger.AGENT_MCP,
        ExperimentMetricsRecalculation.Trigger.API,
        ExperimentMetricsRecalculation.Trigger.API_RETRY,
    }
)

_organization_budget_counter = Counter(
    "experiment_metrics_recalculation_organization_budget",
    "Organization budget checks for token-client recalculations, by outcome.",
    ["outcome"],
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


class RecalculationBudgetExhausted(Throttled):
    """A token client started more recalculations than ORGANIZATION_RECALCULATION_BUDGET allows. The API layer renders
    it as a 429 with a Retry-After header set to the wait for the next token."""

    wait: float | None

    default_code = "recalculation_budget_exhausted"
    default_detail = "Your organization started too many metric recalculations from the API recently."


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


def _organization_bucket_key(experiment: Experiment) -> str:
    return f"experiments_recalculation_rate:{experiment.team.organization_id}"


def spend_organization_budget(experiment: Experiment, trigger: str) -> None:
    """Take one token from the organization budget for a token-client trigger, or raise
    ``RecalculationBudgetExhausted``. Call it only for a run that admission is about to create."""
    if trigger not in _ORGANIZATION_BUDGET_TRIGGERS:
        return

    client = get_client(
        socket_timeout=_BUDGET_REDIS_TIMEOUT_SECONDS, socket_connect_timeout=_BUDGET_REDIS_TIMEOUT_SECONDS
    )
    decision = consume(_organization_bucket_key(experiment), ORGANIZATION_RECALCULATION_BUDGET, client=client)
    if isinstance(decision, BucketUnavailable):
        # Fail open, so a Redis outage never blocks recalculations; the counter makes the outage visible.
        _organization_budget_counter.labels(outcome="unavailable").inc()
        return
    if not decision.allowed:
        _organization_budget_counter.labels(outcome="denied").inc()
        raise RecalculationBudgetExhausted(wait=decision.retry_after)
    _organization_budget_counter.labels(outcome="allowed").inc()


def refund_organization_budget(experiment: Experiment, trigger: str) -> None:
    """Give back the token of a run whose workflow did not start."""
    if trigger not in _ORGANIZATION_BUDGET_TRIGGERS:
        return
    refund(_organization_bucket_key(experiment), ORGANIZATION_RECALCULATION_BUDGET)
    _organization_budget_counter.labels(outcome="refunded").inc()
