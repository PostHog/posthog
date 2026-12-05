import os
import weakref
import threading
from collections.abc import Callable
from functools import partial

from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.integrations.shadow.worker import THREAD_NAME, ShadowJob, ShadowWorker
from posthog.test.waiting import wait_until

READS = "integrations_shadow_read_total"
WAIT_SECONDS = 10


def _sample(kind: str, outcome: str) -> float:
    return REGISTRY.get_sample_value(READS, {"kind": kind, "outcome": outcome}) or 0.0


def _job(run: Callable[[], None], kind: str = "slack") -> ShadowJob:
    return ShadowJob(kind=kind, operation="get", run=run)


def _append_with_thread(ran: list[tuple[int, int]], index: int) -> None:
    ran.append((index, threading.get_ident()))


def _record_thread_and_set(threads: list[threading.Thread], done: threading.Event) -> None:
    threads.append(threading.current_thread())
    done.set()


class _Sample:
    pass


def _hold_sample(sample: _Sample, threads: list[threading.Thread], ran: threading.Event) -> None:
    threads.append(threading.current_thread())
    ran.set()


class TestShadowWorkerDrain(SimpleTestCase):
    @parameterized.expand([("queue_of_one", 1), ("queue_of_three", 3)])
    def test_a_full_queue_counts_dropped_queue_full_and_does_not_raise(self, _name: str, queue_size: int) -> None:
        worker = ShadowWorker(queue_size=queue_size, autostart=False)
        ran: list[int] = []
        before = _sample("github", "dropped_queue_full")

        for index in range(queue_size + 2):
            worker.submit(_job(partial(ran.append, index), kind="github"))
        worker.drain()

        self.assertEqual(_sample("github", "dropped_queue_full") - before, 2)
        self.assertEqual(ran, list(range(queue_size)))

    @parameterized.expand(
        [
            ("value_error", ValueError("a credential value")),
            ("key_error", KeyError("access_token")),
            ("runtime_error", RuntimeError()),
        ]
    )
    def test_a_raising_job_counts_error_and_the_next_job_still_runs(self, _name: str, error: Exception) -> None:
        worker = ShadowWorker(autostart=False)
        ran: list[str] = []
        before = _sample("hubspot", "error")

        def fail() -> None:
            raise error

        worker.submit(_job(fail, kind="hubspot"))
        worker.submit(_job(lambda: ran.append("next"), kind="hubspot"))
        worker.drain()

        self.assertEqual(_sample("hubspot", "error") - before, 1)
        self.assertEqual(ran, ["next"])

    def test_drain_runs_the_queued_jobs_in_order_on_the_calling_thread(self) -> None:
        worker = ShadowWorker(autostart=False)
        ran: list[tuple[int, int]] = []

        for index in range(5):
            worker.submit(_job(partial(_append_with_thread, ran, index)))
        worker.drain()
        worker.drain()

        self.assertEqual(ran, [(index, threading.get_ident()) for index in range(5)])

    def test_drain_without_a_submit_does_nothing(self) -> None:
        ShadowWorker(autostart=False).drain()


class TestShadowWorkerThread(SimpleTestCase):
    def test_runs_jobs_on_one_daemon_thread_and_stops(self) -> None:
        worker = ShadowWorker()
        done = threading.Event()
        threads: list[threading.Thread] = []

        def record_thread() -> None:
            threads.append(threading.current_thread())

        def finish() -> None:
            record_thread()
            done.set()

        worker.submit(_job(record_thread))
        worker.submit(_job(finish))

        self.assertTrue(done.wait(WAIT_SECONDS))
        self.assertTrue(worker.stop(timeout=WAIT_SECONDS))
        self.assertEqual(len({thread.ident for thread in threads}), 1)
        thread = threads[0]
        self.assertNotEqual(thread.ident, threading.get_ident())
        self.assertEqual(thread.name, THREAD_NAME)
        self.assertTrue(thread.daemon)
        self.assertFalse(thread.is_alive())

    def test_frees_the_job_data_while_the_thread_waits_for_the_next_job(self) -> None:
        worker = ShadowWorker()
        sample = _Sample()
        sample_ref = weakref.ref(sample)
        ran = threading.Event()
        threads: list[threading.Thread] = []
        worker.submit(_job(partial(_hold_sample, sample, threads, ran)))
        del sample

        self.assertTrue(ran.wait(WAIT_SECONDS))
        wait_until(lambda: sample_ref() is None, timeout=WAIT_SECONDS, message="the worker kept the last job")
        self.assertTrue(threads[0].is_alive())
        self.assertTrue(worker.stop(timeout=WAIT_SECONDS))

    def test_a_submit_after_stop_starts_a_new_thread(self) -> None:
        worker = ShadowWorker()
        threads: list[threading.Thread] = []
        for _ in range(2):
            done = threading.Event()
            worker.submit(_job(partial(_record_thread_and_set, threads, done)))
            self.assertTrue(done.wait(WAIT_SECONDS))
            self.assertTrue(worker.stop(timeout=WAIT_SECONDS))

        self.assertIsNot(threads[0], threads[1])

    def test_a_new_pid_gets_a_new_queue_and_thread(self) -> None:
        worker = ShadowWorker(queue_size=1)
        started = threading.Event()
        release = threading.Event()
        child_done = threading.Event()
        threads: dict[str, threading.Thread] = {}
        ran: list[str] = []

        def block_parent_thread() -> None:
            threads["parent"] = threading.current_thread()
            started.set()
            release.wait(WAIT_SECONDS)

        def run_in_child() -> None:
            threads["child"] = threading.current_thread()
            child_done.set()

        worker.submit(_job(block_parent_thread))
        self.assertTrue(started.wait(WAIT_SECONDS))
        worker.submit(_job(lambda: ran.append("queued in parent")))
        dropped_before = _sample("slack", "dropped_queue_full")

        with patch("posthog.integrations.shadow.worker.os.getpid", return_value=os.getpid() + 1):
            worker.submit(_job(run_in_child))
            self.assertTrue(child_done.wait(WAIT_SECONDS))
            release.set()
            threads["parent"].join(WAIT_SECONDS)
            self.assertTrue(worker.stop(timeout=WAIT_SECONDS))

        self.assertEqual(_sample("slack", "dropped_queue_full"), dropped_before)
        self.assertIsNot(threads["child"], threads["parent"])
        self.assertFalse(threads["parent"].is_alive())
        self.assertFalse(threads["child"].is_alive())
        self.assertEqual(ran, [])
