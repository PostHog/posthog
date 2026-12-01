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
