from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from temporalio import activity

from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.queries import (
    DISABLED_ESTIMATE_STALE_AFTER,
    ESTIMATE_RETRY_BACKOFF,
    ESTIMATE_STALE_AFTER,
)
from products.replay_vision.backend.temporal.constants import ESTIMATES_MAX_PER_RUN, LIST_STALE_ESTIMATES_TIMEOUT
from products.replay_vision.backend.temporal.decorators import track_activity
from products.replay_vision.backend.temporal.estimates_types import RefreshScannerEstimateInputs
from products.replay_vision.backend.temporal.query_budget import bounded_queries


@activity.defn
@track_activity()
def list_stale_scanner_estimates_activity() -> list[RefreshScannerEstimateInputs]:
    """Scanners whose persisted estimate is missing or past the staleness window.

    Disabled scanners are refreshed too, on a slower clock, so re-enabling one still puts a usable
    number into the quota sum. Enabled scanners come first so they can't starve behind a backlog of
    disabled ones.
    """
    now = timezone.now()
    stale = (
        Q(sweep_state__estimated_at__isnull=True)
        | Q(enabled=True, sweep_state__estimated_at__lt=now - ESTIMATE_STALE_AFTER)
        | Q(enabled=False, sweep_state__estimated_at__lt=now - DISABLED_ESTIMATE_STALE_AFTER)
    )
    # A recent failed attempt is skipped, and a never-computed estimate sorts by that attempt rather
    # than unconditionally first, so one always-failing scanner can't hog the head of every batch.
    backoff = Q(sweep_state__estimate_attempted_at__isnull=True) | Q(
        sweep_state__estimate_attempted_at__lt=now - ESTIMATE_RETRY_BACKOFF
    )
    with bounded_queries(LIST_STALE_ESTIMATES_TIMEOUT):
        rows = list(
            # A scanner with no sweep-state row would read as never estimated and take the first slot of every run.
            ReplayScanner.objects.filter(stale, backoff, sweep_state__isnull=False)
            .order_by(
                "-enabled",
                Coalesce("sweep_state__estimated_at", "sweep_state__estimate_attempted_at").asc(nulls_first=True),
            )
            .values_list("id", "team_id")[:ESTIMATES_MAX_PER_RUN]
        )
    return [RefreshScannerEstimateInputs(scanner_id=scanner_id, team_id=team_id) for scanner_id, team_id in rows]
