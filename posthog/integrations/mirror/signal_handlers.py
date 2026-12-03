"""Mirrors every saved or deleted `Integration` row, also the writes that do not use the SDK, such as a team delete.

The README forbids other receivers on the model. The mirror is the exception: it must see every write while
Django is the source of truth.
"""

from typing import Any

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from posthog.integrations.lifecycle import run_batch_delete_hooks, sdk_runs_hooks
from posthog.integrations.mirror.schedule import schedule_mirror
from posthog.models.integration.model import Integration


@receiver(post_save, sender=Integration, dispatch_uid="integration_mirror_saved")
def mirror_saved_integration(
    sender: type[Integration], instance: Integration, update_fields: Any = None, **kwargs: Any
) -> None:
    schedule_mirror(instance.team_id, instance.kind, instance.id, deleted=False, update_fields=update_fields)


@receiver(post_delete, sender=Integration, dispatch_uid="integration_mirror_deleted")
def mirror_deleted_integration(sender: type[Integration], instance: Integration, **kwargs: Any) -> None:
    if not sdk_runs_hooks():
        run_batch_delete_hooks([instance])
    schedule_mirror(instance.team_id, instance.kind, instance.id, deleted=True)
