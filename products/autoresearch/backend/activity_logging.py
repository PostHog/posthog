"""Activity-log receiver for the project-wide autoresearch settings.

The settings hold the project's own training spend cap, which decides what autoresearch may spend,
so every change needs a visible author. The module stays import-light because `apps.py` imports it
at `django.setup()` in every process.
"""

from typing import Any

from posthog.models.activity_logging.activity_log import AuditableScope, Detail, changes_between, log_activity
from posthog.models.signals import model_activity_signal, mutable_receiver
from posthog.models.team import Team
from posthog.models.user import User

from products.autoresearch.backend.models import AutoresearchProjectSettings


@mutable_receiver(model_activity_signal, sender=AutoresearchProjectSettings)
def handle_autoresearch_project_settings_change(
    sender: type[AutoresearchProjectSettings],
    scope: AuditableScope,
    before_update: AutoresearchProjectSettings | None,
    after_update: AutoresearchProjectSettings | None,
    activity: str,
    user: User | None,
    was_impersonated: bool = False,
    **kwargs: Any,
) -> None:
    instance = after_update or before_update
    if instance is None:
        return
    # A missing row means no choice was made, so a new row is diffed against an empty one and the
    # first cap a project sets shows as a change.
    previous = before_update or AutoresearchProjectSettings(team_id=instance.team_id)
    log_activity(
        organization_id=Team.objects.filter(id=instance.team_id).values_list("organization_id", flat=True).first(),
        team_id=instance.team_id,
        user=user,
        was_impersonated=was_impersonated,
        item_id=instance.pk,
        scope=scope,
        activity=activity,
        detail=Detail(
            name="Autoresearch settings",
            changes=changes_between(scope, previous=previous, current=after_update),
        ),
    )
