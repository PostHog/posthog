from django.db import IntegrityError, transaction

from posthog.dataclasses import frozen
from posthog.models import Team

from ..models import TodaySeasonalProgress


@frozen
class Progress:
    completed_keys: list[str]
    dismissed: bool


EMPTY = Progress(completed_keys=[], dismissed=False)


def get_progress(*, team: Team, user_id: int, campaign: str) -> Progress:
    row = (
        TodaySeasonalProgress.objects.for_team(_canonical(team), canonical=True)
        .filter(user_id=user_id, campaign=campaign)
        .values("completed_keys", "dismissed")
        .first()
    )
    if row is None:
        return EMPTY
    keys = row["completed_keys"] if isinstance(row["completed_keys"], list) else []
    return Progress(completed_keys=[key for key in keys if isinstance(key, str)], dismissed=row["dismissed"])


def set_progress(*, team: Team, user_id: int, campaign: str, progress: Progress) -> Progress:
    team_id = _canonical(team)
    fields = {"completed_keys": progress.completed_keys, "dismissed": progress.dismissed}
    try:
        with transaction.atomic():
            TodaySeasonalProgress.objects.for_team(team_id, canonical=True).update_or_create(
                team_id=team_id, user_id=user_id, campaign=campaign, defaults=fields
            )
    except IntegrityError:
        TodaySeasonalProgress.objects.for_team(team_id, canonical=True).filter(
            user_id=user_id, campaign=campaign
        ).update(**fields)
    return progress


def reset_progress(*, team: Team, user_id: int, campaign: str) -> None:
    TodaySeasonalProgress.objects.for_team(_canonical(team), canonical=True).filter(
        user_id=user_id, campaign=campaign
    ).delete()


def delete_for_teams(team_ids: list[int]) -> None:
    TodaySeasonalProgress.objects.unscoped().filter(team_id__in=team_ids).delete()


def delete_for_user(user_id: int) -> None:
    TodaySeasonalProgress.objects.unscoped().filter(user_id=user_id).delete()


def _canonical(team: Team) -> int:
    return team.parent_team_id or team.id
