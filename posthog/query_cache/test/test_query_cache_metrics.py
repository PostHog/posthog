from django.test import SimpleTestCase

from celery import Celery
from prometheus_client import REGISTRY

from posthog.query_cache.metrics import count_cache_write_data, count_query_cache_hit

celery_app = Celery("query_cache_metrics_test", set_as_current=False)


@celery_app.task
def _count_from_a_celery_task() -> None:
    count_query_cache_hit(hit="miss", trigger="")
    count_cache_write_data(123)


class TestQueryCacheMetrics(SimpleTestCase):
    def test_celery_task_counts_on_the_scraped_registry(self) -> None:
        hit_labels = {"cache_hit": "miss", "trigger": ""}
        hits_before = REGISTRY.get_sample_value("posthog_query_cache_hit_total", hit_labels) or 0
        bytes_before = REGISTRY.get_sample_value("posthog_query_cache_write_bytes_total") or 0

        _count_from_a_celery_task.apply().get()

        assert REGISTRY.get_sample_value("posthog_query_cache_hit_total", hit_labels) == hits_before + 1
        assert REGISTRY.get_sample_value("posthog_query_cache_write_bytes_total") == bytes_before + 123
