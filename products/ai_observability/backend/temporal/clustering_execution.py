from temporalio.exceptions import ApplicationError


def require_current_job(team_id: int, job_id: str, job_scope: str) -> str:
    from ..facade.api import is_current_clustering_job

    if not is_current_clustering_job(team_id, job_id, job_scope):
        raise ApplicationError("Clustering is disabled or the job has changed", non_retryable=True)
    return job_scope


def save_pattern_focus_snapshot(team_id: int, scope: str, focus: str) -> None:
    from django.utils import timezone

    from ..models.clustering_job import PatternFocusSnapshot

    PatternFocusSnapshot.objects.for_team(team_id).update_or_create(
        team_id=team_id, scope=scope, defaults={"last_emitted_at": timezone.now}, create_defaults={"focus": focus}
    )
