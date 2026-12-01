"""Decorators that instrument Replay Vision activity bodies."""

import time
import inspect
from collections.abc import Callable
from functools import wraps
from typing import Any, TypeVar, cast

from django.conf import settings

from asgiref.sync import sync_to_async

from posthog.temporal.common.utils import close_stale_db_connections

from products.replay_vision.backend.temporal.metrics import record_activity_duration

F = TypeVar("F", bound=Callable[..., Any])


def track_activity(name: str | None = None) -> Callable[[F], F]:
    """Wrap an activity body to record `replay_vision_activity_duration_seconds`; apply below `@activity.defn`."""

    def decorator(fn: F) -> F:
        label = name or fn.__name__

        def _record(status: str, started: float) -> None:
            record_activity_duration(label, status, time.monotonic() - started)

        if inspect.iscoroutinefunction(fn):

            @wraps(fn)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                # Async ORM calls run on the same long-lived thread, so the same dead connections pile up there.
                # Skipped in tests, as close_db_connections does, because it touches Django connections in tests without DB access.
                if not settings.TEST:
                    await sync_to_async(close_stale_db_connections)()
                started = time.monotonic()
                try:
                    result = await fn(*args, **kwargs)
                except Exception:
                    _record("failed", started)
                    raise
                _record("succeeded", started)
                return result

            return cast(F, async_wrapper)

        @wraps(fn)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            # Long-lived worker threads accumulate expired Postgres connections between activity runs.
            close_stale_db_connections()
            started = time.monotonic()
            try:
                result = fn(*args, **kwargs)
            except Exception:
                _record("failed", started)
                raise
            _record("succeeded", started)
            return result

        return cast(F, sync_wrapper)

    return decorator
