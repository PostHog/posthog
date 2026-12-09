from django.test import SimpleTestCase

import responses
from prometheus_client import REGISTRY

from posthog.egress.brevo import brevo_request

_KEY = "xkeysib-invented-secret-value"


def _brevo_label_values() -> list[str]:
    return [
        value
        for metric in REGISTRY.collect()
        if metric.name.startswith("egress_api_")
        for sample in metric.samples
        if sample.labels.get("domain") == "brevo"
        for value in sample.labels.values()
    ]


def _request_count(endpoint: str, status_code: str) -> float:
    labels = {
        "domain": "brevo",
        "scope": "",
        "method": "GET",
        "endpoint": endpoint,
        "status_code": status_code,
        "source": "test",
    }
    return REGISTRY.get_sample_value("egress_api_requests_total", labels) or 0


class TestBrevoTransport(SimpleTestCase):
    @responses.activate
    def test_requests_record_one_series_per_endpoint_and_never_the_key(self) -> None:
        endpoint = "/v3/contacts/lists/{id}/contacts"
        before_ok, before_limited = _request_count(endpoint, "200"), _request_count(endpoint, "429")
        responses.get("https://api.brevo.com/v3/contacts/lists/2/contacts", json={"contacts": [], "count": 0})
        responses.get("https://api.brevo.com/v3/contacts/lists/3/contacts", status=429, json={"message": "slow"})

        for list_id in (2, 3):
            brevo_request("GET", f"/contacts/lists/{list_id}/contacts", api_key=_KEY, source="test", timeout=10)

        assert responses.calls[0].request.headers["api-key"] == _KEY
        assert responses.calls[0].request.headers["Accept"] == "application/json"
        assert _request_count(endpoint, "200") == before_ok + 1
        assert _request_count(endpoint, "429") == before_limited + 1
        assert all(_KEY not in value for value in _brevo_label_values())

    @responses.activate
    def test_a_full_url_is_refused_before_the_key_leaves(self) -> None:
        with self.assertRaises(ValueError):
            brevo_request("GET", "https://attacker.example.com/v3/account", api_key=_KEY, source="test", timeout=10)

        assert len(responses.calls) == 0
