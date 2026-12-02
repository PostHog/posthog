import uuid
from collections.abc import Callable, Mapping

from django.test import SimpleTestCase

import responses
from parameterized import parameterized
from prometheus_client import REGISTRY, Counter, Gauge

from posthog.egress.limiter.policies import Priority, per_minute_and_hourly_policy
from posthog.egress.observability.observability import (
    EgressMetrics,
    RateLimitSnapshot,
    default_normalize_endpoint,
    float_header,
)
from posthog.egress.transport.domain import EgressBudget, EgressDomain, EgressDomainClient
from posthog.egress.transport.transport import EgressBudgetExhausted

_URL = "https://api.example.com/v1/items/42"


def _parse_headers(headers: Mapping[str, str] | None, _url: str | None) -> RateLimitSnapshot:
    return RateLimitSnapshot(resource="core", remaining=float_header(headers, "X-Remaining"))


def _budget(per_minute: int) -> EgressBudget:
    return EgressBudget(
        policy=per_minute_and_hourly_policy(
            per_minute_setting="EGRESS_TEST_DECLARED_PER_MINUTE_BUDGET",
            per_minute_default=per_minute,
            hourly_setting="EGRESS_TEST_DECLARED_HOURLY_BUDGET",
            hourly_default=1_000,
        ),
        owner_kind="account",
        default_priority=Priority.NORMAL,
    )


def _client(*, budget: EgressBudget | None, fixed_scope: str | None) -> EgressDomainClient:
    return EgressDomainClient(
        EgressDomain(
            name=f"egress_test_{uuid.uuid4().hex[:8]}",
            budget=budget,
            fixed_scope=fixed_scope,
            endpoint_normalizer=default_normalize_endpoint,
            header_parser=_parse_headers,
        )
    )


class TestEgressDomainClient(SimpleTestCase):
    @parameterized.expand(
        [
            ("gated_with_fixed_scope", _budget(per_minute=100), "default", "default", 7.0),
            ("record_only_without_scope", None, None, "", None),
        ]
    )
    @responses.activate
    def test_request_records_on_the_shared_family_under_the_domain_label(
        self,
        _name: str,
        budget: EgressBudget | None,
        fixed_scope: str | None,
        scope_label: str,
        remaining: float | None,
    ) -> None:
        responses.add(responses.GET, _URL, status=200, headers={"X-Remaining": "7"})
        client = _client(budget=budget, fixed_scope=fixed_scope)

        client.request("GET", _URL, source="test", headers={"Authorization": "Bearer secret-token"})

        domain = client.domain.name
        assert responses.calls[0].request.headers["Authorization"] == "Bearer secret-token"
        request_labels = {
            "domain": domain,
            "scope": scope_label,
            "method": "GET",
            "endpoint": "/v1/items/{id}",
            "status_code": "200",
            "source": "test",
        }
        assert REGISTRY.get_sample_value("egress_api_requests_total", request_labels) == 1
        gauge_labels = {"domain": domain, "scope": scope_label, "resource": "core"}
        assert REGISTRY.get_sample_value("egress_api_rate_limit_remaining", gauge_labels) == remaining

    @responses.activate
    def test_gated_domain_sheds_a_sheddable_call_once_its_budget_is_spent(self) -> None:
        responses.add(responses.GET, _URL, status=200)
        client = _client(budget=_budget(per_minute=1), fixed_scope="default")

        client.request("GET", _URL, source="test")
        with self.assertRaises(EgressBudgetExhausted):
            client.request("GET", _URL, source="test")

        assert len(responses.calls) == 1

    @parameterized.expand(
        [
            (
                "critical_default_lane",
                lambda: EgressBudget(
                    policy=_budget(1).policy, owner_kind="account", default_priority=Priority.CRITICAL
                ),
            ),
            (
                "scope_over_a_fixed_scope",
                lambda: _client(budget=None, fixed_scope="default").request("GET", _URL, source="test", scope="other"),
            ),
        ]
    )
    def test_declaration_refuses(self, _name: str, misuse: Callable[[], object]) -> None:
        with self.assertRaises(ValueError):
            misuse()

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
    def test_shared_family_refuses_metrics_without_a_leading_domain_label(
        self, _name: str, counter_labels: list[str], gauge_labels: list[str] | None
    ) -> None:
        counter = Counter("egress_test_requests", "", labelnames=counter_labels, registry=None)
        gauge = Gauge("egress_test_remaining", "", labelnames=gauge_labels, registry=None) if gauge_labels else None

        with self.assertRaises(ValueError):
            EgressMetrics(request_counter=counter, remaining_gauge=gauge, domain="example")
