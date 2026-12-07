from celery import shared_task

from posthog.models import Team
from posthog.scoping_audit import skip_team_scope_audit

from ..logic.clustering.focus_snapshot_queries import purge_unreferenced_focus_snapshots
from ..models.clustering_job import PatternFocusSnapshot


@shared_task(ignore_result=True)
@skip_team_scope_audit
def schedule_pattern_focus_retention() -> None:
    team_ids = PatternFocusSnapshot.objects.unscoped().order_by().values_list("team_id", flat=True).distinct()
    for team_id in team_ids.iterator():
        expire_pattern_focus_snapshots.delay(team_id)


@shared_task(ignore_result=True)
def expire_pattern_focus_snapshots(team_id: int) -> None:
    team = Team.objects.filter(pk=team_id).first()
    if team:
        purge_unreferenced_focus_snapshots(team)
