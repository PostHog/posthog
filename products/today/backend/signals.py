from typing import Any

from django.db.models.signals import post_delete
from django.dispatch import receiver

from posthog.models.user import User


@receiver(post_delete, sender=User)
def delete_seasonal_progress_for_deleted_user(sender: type[User], instance: User, **kwargs: Any) -> None:
    from products.today.backend.logic.seasonal_progress import delete_for_user  # noqa: PLC0415

    delete_for_user(instance.id)
