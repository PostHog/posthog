import os
import warnings
import threading

from django.test import SimpleTestCase

from posthog.integrations.shadow.sampler import TokenBucket

WAIT_SECONDS = 10


class TestForkSafeLock(SimpleTestCase):
    def test_a_forked_child_can_take_a_lock_that_another_parent_thread_held(self) -> None:
        bucket = TokenBucket()
        holding = threading.Event()
        release = threading.Event()

        def hold_lock() -> None:
            with bucket._lock:
                holding.set()
                release.wait(WAIT_SECONDS)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(holding.wait(WAIT_SECONDS))
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                pid = os.fork()
            if pid == 0:
                os._exit(0 if bucket._lock._lock.acquire(timeout=WAIT_SECONDS) else 1)
            _, status = os.waitpid(pid, 0)
        finally:
            release.set()
            holder.join(WAIT_SECONDS)

        self.assertEqual(os.waitstatus_to_exitcode(status), 0)
