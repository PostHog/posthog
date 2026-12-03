from typing import Any

from django.db.models.signals import post_delete
from django.dispatch import receiver

from posthog.models.user import User


@receiver(post_delete, sender=User)
def delete_today_data_for_deleted_user(sender: type[User], instance: User, **kwargs: Any) -> None:
    from products.today.backend.logic import places, seasonal_progress  # noqa: PLC0415

    seasonal_progress.delete_for_user(instance.id)
    places.delete_for_user(instance.id)
