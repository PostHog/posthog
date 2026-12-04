from collections.abc import Mapping

from django.test import SimpleTestCase

from parameterized import parameterized
from prometheus_client import REGISTRY, Counter, Gauge

from posthog.egress.observability.observability import (
    EgressMetrics,
    EgressObservability,
    RateLimitSnapshot,
    float_header,
    shared_egress_metrics,
)

_SECRET = "secret-token-value"


def _parse_headers(headers: Mapping[str, str] | None, _url: str | None) -> RateLimitSnapshot:
    return RateLimitSnapshot(resource="core", remaining=float_header(headers, "X-Remaining"))


def _shared_family_label_values() -> list[str]:
    return [
        value
        for metric in REGISTRY.collect()
        if metric.name.startswith("egress_api_")
        for sample in metric.samples
        for value in sample.labels.values()
    ]


class TestSharedEgressMetrics(SimpleTestCase):
    def test_records_counter_and_gauges_under_the_domain_label(self) -> None:
        observability = EgressObservability(shared_egress_metrics("shared_family_test"), parser=_parse_headers)

        observability.record_response(
            200,
            {"X-Remaining": "7", "Authorization": f"Bearer {_SECRET}"},
            source="test",
            scope="default",
            request_method="get",
            request_url=f"https://api.example.com/v1/items/42?api_key={_SECRET}",
        )
        observability.record_exception(source="test", method="post", url="https://api.example.com/v1/items")

        assert (
            REGISTRY.get_sample_value(
                "egress_api_requests_total",
                {
                    "domain": "shared_family_test",
                    "scope": "default",
                    "method": "GET",
                    "endpoint": "/v1/items/{id}",
                    "status_code": "200",
                    "source": "test",
                },
            )
            == 1
        )
        assert (
            REGISTRY.get_sample_value(
                "egress_api_requests_total",
                {
                    "domain": "shared_family_test",
                    "scope": "",
                    "method": "POST",
                    "endpoint": "/v1/items",
                    "status_code": "exception",
                    "source": "test",
                },
            )
            == 1
        )
        assert (
            REGISTRY.get_sample_value(
                "egress_api_rate_limit_remaining",
                {"domain": "shared_family_test", "scope": "default", "resource": "core"},
            )
            == 7
        )
        assert not any(_SECRET in value for value in _shared_family_label_values())

    @parameterized.expand(
        [
            ("counter_without_domain", ["scope", "method", "endpoint", "status_code", "source"], None),
            (
                "gauge_without_domain",
                ["domain", "scope", "method", "endpoint", "status_code", "source"],
                ["scope", "resource"],
            ),
        ]
    )
    def test_refuses_metrics_without_a_leading_domain_label(
        self, _name: str, counter_labels: list[str], gauge_labels: list[str] | None
    ) -> None:
        counter = Counter("egress_test_requests", "", labelnames=counter_labels, registry=None)
        gauge = Gauge("egress_test_remaining", "", labelnames=gauge_labels, registry=None) if gauge_labels else None

        with self.assertRaises(ValueError):
            EgressMetrics(request_counter=counter, remaining_gauge=gauge, domain="example")
