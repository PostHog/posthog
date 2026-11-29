from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from django.db.models.signals import post_save

from products.access_control.backend.models.role import Role


def connect_role_created_receiver(
    *,
    on_role_created: Callable[[UUID, UUID], None],
    dispatch_uid: str,
) -> None:
    """Call ``on_role_created(role_id, organization_id)`` when a new ``Role`` is created."""

    def _role_saved(sender: object, instance: Role, created: bool = False, **kwargs: object) -> None:
        if created:
            on_role_created(instance.id, instance.organization_id)

    post_save.connect(_role_saved, sender=Role, weak=False, dispatch_uid=dispatch_uid)
