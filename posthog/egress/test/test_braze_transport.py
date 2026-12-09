from django.test import SimpleTestCase, override_settings

import responses
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.egress.braze import braze_request

_KEY = "fake-braze-rest-key"


def _requests(endpoint: str) -> float:
    labels = {
        "domain": "braze",
        "scope": "",
        "method": "GET",
        "endpoint": endpoint,
        "status_code": "200",
        "source": "test",
    }
    return REGISTRY.get_sample_value("egress_api_requests_total", labels) or 0


@override_settings(MESSAGING_BRAZE_API_URL="")
class TestBrazeTransport(SimpleTestCase):
    @responses.activate
    def test_each_instance_gets_the_key_and_records_one_endpoint_label(self) -> None:
        responses.get("https://rest.iad-01.braze.com/templates/email/info", json={"message": "success"})
        responses.get("https://rest.fra-02.braze.eu/templates/email/info", json={"message": "success"})
        before = _requests("/templates/email/info")

        for instance, template_id in (("US-01", "tpl-a"), ("EU-02", "tpl-b")):
            braze_request(
                "GET",
                "/templates/email/info",
                instance=instance,
                api_key=_KEY,
                source="test",
                timeout=5,
                params={"email_template_id": template_id},
            )

        assert [call.request.headers["Authorization"] for call in responses.calls] == [f"Bearer {_KEY}"] * 2
        assert _requests("/templates/email/info") - before == 2
        labels = {
            value
            for metric in REGISTRY.collect()
            if metric.name.startswith("egress_api_")
            for sample in metric.samples
            if sample.labels.get("domain") == "braze"
            for value in sample.labels.values()
        }
        assert not any("braze.com" in value or "braze.eu" in value or "tpl-" in value for value in labels)
        assert _KEY not in labels

    @parameterized.expand([("relative", "segments/list"), ("another_host", "//attacker.example.com/x")])
    def test_a_path_that_could_leave_the_instance_is_refused(self, _name: str, path: str) -> None:
        with self.assertRaises(ValueError):
            braze_request("GET", path, instance="US-01", api_key=_KEY, source="test", timeout=5)

    def test_an_instance_braze_doesnt_have_is_refused(self) -> None:
        with self.assertRaises(KeyError):
            braze_request("GET", "/segments/list", instance="evil.example.com", api_key=_KEY, source="test", timeout=5)
