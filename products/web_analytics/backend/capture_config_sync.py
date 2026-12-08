from functools import partial

from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from products.web_analytics.backend.models import SavedHeatmap

DEFAULT_LIST_INPUTS = ("url", "data_url", "deleted", "is_prewarm")
CHANGED_ATTR = "_default_capture_list_changed"


@receiver(pre_save, sender=SavedHeatmap)
def detect_default_list_change(
    sender: type[SavedHeatmap], instance: SavedHeatmap, update_fields: frozenset[str] | None = None, **kwargs: object
) -> None:
    instance.__dict__.pop(CHANGED_ATTR, None)
    if update_fields is not None and update_fields.isdisjoint(DEFAULT_LIST_INPUTS):
        return
    if instance._state.adding:
        changed = not instance.deleted and not instance.is_prewarm
    else:
        previous = (
            SavedHeatmap.objects.filter(team_id=instance.team_id, id=instance.id).values(*DEFAULT_LIST_INPUTS).first()
        )
        changed = previous is None or any(previous[field] != getattr(instance, field) for field in DEFAULT_LIST_INPUTS)
    if changed:
        setattr(instance, CHANGED_ATTR, True)


@receiver(post_save, sender=SavedHeatmap)
def rebuild_sdk_config(sender: type[SavedHeatmap], instance: SavedHeatmap, **kwargs: object) -> None:
    if not instance.__dict__.pop(CHANGED_ATTR, False):
        return

    from posthog.tasks.remote_config import update_team_remote_config

    from products.web_analytics.backend.capture_settings import uses_saved_heatmap_default

    if uses_saved_heatmap_default(instance.team):
        transaction.on_commit(partial(update_team_remote_config.delay, instance.team_id))
