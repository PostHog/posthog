import os
import weakref
import threading
from types import TracebackType


class ForkSafeLock:
    """A lock that a forked child process always gets in the unlocked state.

    Celery prefork and granian fork worker processes from a parent that can run threads. When another
    thread holds a plain lock at the fork, the child gets the lock locked with no thread to release it.
    The shadow sampler runs on the caller's thread, so such a lock would block user reads for ever.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        _LOCKS.add(self)

    def __enter__(self) -> "ForkSafeLock":
        self._lock.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._lock.release()


_LOCKS: "weakref.WeakSet[ForkSafeLock]" = weakref.WeakSet()


def _renew_locks_in_child() -> None:
    for lock in list(_LOCKS):
        lock._lock = threading.Lock()


os.register_at_fork(after_in_child=_renew_locks_in_child)
