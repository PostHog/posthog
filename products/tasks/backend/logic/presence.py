from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from posthog.models.user_push_token import UserPushToken

from products.tasks.backend.models import TASK_PRESENCE_TTL_SECONDS, Task, TaskPresence


def record_presence(task: Task, *, user_id: int, device_id: str) -> None:
    """Mark ``device_id`` as watching ``task`` for the next TTL window.

    ``device_id`` is the caller's UserPushToken UUID on mobile, or a per-tab ID on the web.
    """
    push_token = UserPushToken.objects.filter(user_id=user_id, id=device_id).first()
    expires_at = timezone.now() + timedelta(seconds=TASK_PRESENCE_TTL_SECONDS)

    if push_token is not None:
        # nosemgrep: idor-lookup-without-team — team scope is enforced by TaskScopedManager
        # and via the `task` FK, which the caller fetched through a visibility check.
        TaskPresence.objects.update_or_create(
            task=task,
            push_token=push_token,
            defaults={"team": task.team, "user_id": user_id, "device_id": device_id, "expires_at": expires_at},
        )
        return

    # Web tabs have no push token, and nothing in the database keeps their rows unique, so a
    # concurrent first beacon can leave a duplicate. Both expire, and leaving deletes both.
    web_rows = TaskPresence.objects.filter(task=task, user_id=user_id, device_id=device_id, push_token__isnull=True)
    if not web_rows.update(expires_at=expires_at, last_seen_at=timezone.now()):
        TaskPresence.objects.create(
            team=task.team, task=task, user_id=user_id, device_id=device_id, expires_at=expires_at
        )


def clear_presence(task: Task, *, user_id: int, device_id: str) -> None:
    TaskPresence.objects.filter(task=task, user_id=user_id).filter(
        Q(push_token_id=device_id) | Q(device_id=device_id)
    ).delete()
