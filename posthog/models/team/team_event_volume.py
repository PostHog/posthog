from typing import ClassVar, Optional, Self

from django.db import models

from posthog.models.scoping.manager import EnvironmentScopedManager
from posthog.models.team import Team


class TeamEventVolume(models.Model):
    team = models.OneToOneField(Team, on_delete=models.CASCADE, primary_key=True, db_constraint=False)
    events_last_year = models.BigIntegerField()
    computed_at = models.DateTimeField()

    objects: ClassVar[EnvironmentScopedManager[Self]] = EnvironmentScopedManager()


def events_last_year_for(team_id: int) -> Optional[int]:
    return TeamEventVolume.objects.for_team(team_id).values_list("events_last_year", flat=True).first()
