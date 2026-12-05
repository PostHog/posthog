"""Keeps an organization alert when the team it is homed on is deleted.

`cascade_project_alerts` leaves these rows out of the team's cascade, so this receiver must move or
delete every one of them, or they stay behind on a team that no longer exists.
"""

from django.db.models import QuerySet
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone as django_timezone

from posthog.models.organization import Organization
from posthog.models.team.team import Team

from products.alerts_platform.backend.logic import platform_lifecycle


def _deleting_team_ids(*, origin: object, instance: Team, using: str) -> set[int]:
    """Every team the delete that `origin` started removes, so no alert moves to a team that goes too."""
    teams = Team.objects.using(using)
    if isinstance(origin, Organization):
        return set(teams.filter(organization_id=origin.id).values_list("id", flat=True))
    if isinstance(origin, QuerySet):
        if origin.model is Team:
            return set(origin.using(using).values_list("id", flat=True))
        if origin.model is Organization:
            return set(teams.filter(organization__in=origin.using(using)).values_list("id", flat=True))
    return {instance.id}


@receiver(pre_delete, sender=Team, dispatch_uid="alerts_platform_rehome_organization_alerts_before_team_delete")
def rehome_organization_alerts_before_team_delete(
    sender: type[Team], instance: Team, using: str, origin: object, **kwargs: object
) -> None:
    def replacement_team_id() -> int | None:
        # The organization's oldest surviving project, the home a new alert takes when no project is named.
        return (
            Team.objects.using(using)
            .filter(organization_id=instance.organization_id, parent_team_id__isnull=True)
            .exclude(id__in=_deleting_team_ids(origin=origin, instance=instance, using=using))
            .order_by("id")
            .values_list("id", flat=True)
            .first()
        )

    platform_lifecycle.rehome_organization_alerts(
        from_team_id=instance.id, replacement_team_id=replacement_team_id, now=django_timezone.now()
    )
