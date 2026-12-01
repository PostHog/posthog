from celery import shared_task

from posthog.models.scoping import with_team_scope
from posthog.tasks.utils import CeleryQueue


@shared_task(ignore_result=True, queue=CeleryQueue.DEFAULT.value, soft_time_limit=30, time_limit=45)
@with_team_scope()
def refresh_agent_history_task(team_id: int, user_id: int) -> None:
    from posthog.models import Team, User
    from posthog.models.file_system.agent_history import refresh_agent_history

    team = Team.objects.filter(id=team_id).first()
    user = User.objects.filter(id=user_id, is_active=True).first()
    if team is not None and user is not None:
        refresh_agent_history(team, user)
