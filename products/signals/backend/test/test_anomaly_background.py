import threading

from unittest.mock import patch

from django.test import SimpleTestCase

from posthog.clickhouse.query_tagging import get_query_tags, tags_context

from products.signals.backend.anomaly_scores.background import BackgroundReads


class TestBackgroundReads(SimpleTestCase):
    def test_a_read_on_a_worker_thread_keeps_the_query_tags_of_the_request(self) -> None:
        with (
            patch("products.signals.backend.anomaly_scores.background.TEST", False),
            tags_context(team_id=42),
            BackgroundReads() as reads,
        ):
            caller = threading.current_thread()
            read = reads.start(lambda: (threading.current_thread() is not caller, get_query_tags().team_id))

            assert read.result() == (True, 42)

    def test_a_read_runs_in_the_caller_while_every_worker_is_busy_and_on_a_worker_once_one_is_free(self) -> None:
        caller = threading.current_thread()
        release = threading.Event()

        def on_worker() -> bool:
            return threading.current_thread() is not caller

        with (
            patch("products.signals.backend.anomaly_scores.background.TEST", False),
            patch("products.signals.backend.anomaly_scores.background._SLOTS", threading.BoundedSemaphore(1)),
        ):
            with BackgroundReads() as reads:
                busy = reads.start(lambda: release.wait(timeout=10) and on_worker())
                crowded = reads.start(on_worker)
                release.set()

            with BackgroundReads() as reads:
                freed = reads.start(on_worker)

        assert (busy.result(), crowded.result(), freed.result()) == (True, False, True)
