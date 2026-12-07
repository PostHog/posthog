from datetime import timedelta
from itertools import batched

from django.utils import timezone

from posthog.clickhouse.workload import Workload
from posthog.models import Team

from ...models.clustering_job import PatternFocusSnapshot
from .constants import LATEST_RUN_LOOKBACK_DAYS
from .latest_run_queries import load_retained_focus_scopes


def load_recent_focus(team: Team, scope: str) -> str | None:
    return (
        PatternFocusSnapshot.objects.for_team(team.pk)
        .filter(scope=scope, last_emitted_at__gte=timezone.now() - timedelta(days=LATEST_RUN_LOOKBACK_DAYS))
        .values_list("focus", flat=True)
        .first()
    )


def purge_unreferenced_focus_snapshots(team: Team) -> None:
    now = timezone.now()
    snapshots = PatternFocusSnapshot.objects.for_team(team.pk)
    snapshots.filter(last_emitted_at__lt=now - timedelta(days=LATEST_RUN_LOOKBACK_DAYS)).delete()
    # Capture ingests the referencing event asynchronously. A new emission also moves the row out of this queryset.
    candidates = snapshots.filter(last_emitted_at__lt=now - timedelta(days=1))
    scopes = candidates.order_by("pk").values_list("scope", flat=True).iterator(chunk_size=100)
    for batch in batched(scopes, 100, strict=False):
        retained = load_retained_focus_scopes(team, None, list(batch), workload=Workload.OFFLINE)
        candidates.filter(scope__in=set(batch) - retained).delete()
