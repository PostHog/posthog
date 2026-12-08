from typing import Any

from django.contrib.auth.signals import user_logged_in
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.http import HttpRequest

from posthog.models.user import User
from posthog.session.models import Session


@receiver(post_delete, sender=User)
def delete_sessions_on_user_deletion(sender: type[User], instance: User, **kwargs: object) -> None:
    """Purge a deleted user's login session rows.

    `Session.user_id` is a plain BigIntegerField (no FK), so there is no cascade — without this the
    deleted user's ip / location / user-agent would linger on the row until the session expires.
    """
    Session.objects.filter(user_id=instance.pk).delete()


@receiver(user_logged_in)
def bind_account_set(sender: Any, request: HttpRequest | None, user: User, **kwargs: Any) -> None:
    from posthog.session.account_switching import bind_account_set_on_login  # noqa: PLC0415

    bind_account_set_on_login(request, user)
