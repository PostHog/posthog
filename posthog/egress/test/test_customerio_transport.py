import uuid

from django.test import SimpleTestCase

import responses
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.egress.customerio.transport import CustomerIOEgressBudgetExhausted, CustomerIORegion, customerio_request
from posthog.egress.observability.observability import scope_fingerprint

_US = "https://api.customer.io/v1/customers/attributes"
_EU = "https://beta-api-eu.customer.io/v1/customers/attributes"


def _customerio_label_values() -> list[str]:
    return [
        value
        for metric in REGISTRY.collect()
        if metric.name.startswith("egress_api_")
        for sample in metric.samples
        if sample.labels.get("domain") == "customerio"
        for value in sample.labels.values()
    ]


def _post(api_key: str, region: CustomerIORegion = "us", path: str = "/customers/attributes") -> int:
    return customerio_request(
        "POST", path, api_key=api_key, region=region, source="test", timeout=5, json={"ids": ["1"]}
    ).status_code


class TestCustomerIOTransport(SimpleTestCase):
    def test_each_region_gets_the_key_as_a_bearer_and_records_it_only_as_a_fingerprint(self) -> None:
        api_key = f"fake-cio-{uuid.uuid4().hex}"
        with responses.RequestsMock() as customerio:
            customerio.add(responses.POST, _US, json={"customers": []})
            customerio.add(responses.POST, _EU, json={"customers": []})

            _post(api_key, "us")
            _post(api_key, "eu")

            assert [call.request.headers["Authorization"] for call in customerio.calls] == [f"Bearer {api_key}"] * 2
        labels = {
            "domain": "customerio",
            "scope": scope_fingerprint(api_key),
            "method": "POST",
            "endpoint": "/v1/customers/attributes",
            "status_code": "200",
            "source": "test",
        }
        assert REGISTRY.get_sample_value("egress_api_requests_total", labels) == 2
        assert api_key not in _customerio_label_values()

    def test_a_redirect_comes_back_to_the_caller_and_the_key_never_follows_it(self) -> None:
        with responses.RequestsMock() as customerio:
            customerio.add(responses.POST, _US, status=301, headers={"Location": "https://attacker.example.com/"})

            assert _post(f"fake-cio-{uuid.uuid4().hex}") == 301

            assert len(customerio.calls) == 1

    @parameterized.expand(
        [("per_second", "CUSTOMERIO_EGRESS_PER_SECOND_BUDGET"), ("per_minute", "CUSTOMERIO_EGRESS_PER_MINUTE_BUDGET")]
    )
    def test_a_spent_key_budget_sheds_the_next_call_for_that_key_only(self, _name: str, setting: str) -> None:
        api_key = f"fake-cio-{uuid.uuid4().hex}"
        with self.settings(**{setting: 1}), responses.RequestsMock() as customerio:
            customerio.add(responses.POST, _US, json={"customers": []})

            _post(api_key)
            with self.assertRaises(CustomerIOEgressBudgetExhausted):
                _post(api_key)
            _post(f"fake-cio-{uuid.uuid4().hex}")

            assert len(customerio.calls) == 2

    @parameterized.expand(
        [
            ("full_url", "https://attacker.example.com/v1/customers"),
            ("dot_segment", "/customers/../exports"),
            ("query", "/customers?id_type=email"),
            ("no_slash", "customers/attributes"),
        ]
    )
    def test_a_path_that_isnt_plain_segments_is_refused_before_the_key_leaves(self, _name: str, path: str) -> None:
        with responses.RequestsMock() as customerio:
            with self.assertRaises(ValueError):
                _post(f"fake-cio-{uuid.uuid4().hex}", path=path)

            assert len(customerio.calls) == 0
