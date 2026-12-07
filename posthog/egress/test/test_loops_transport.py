import uuid

from django.test import SimpleTestCase, override_settings

import responses
from prometheus_client import REGISTRY

from posthog.egress.limiter.policies import resolve_policy
from posthog.egress.loops.limiter import loops_key_budget_key
from posthog.egress.loops.transport import LoopsEgressBudgetExhausted, loops_request
from posthog.egress.observability.observability import scope_fingerprint

_BASE_URL = "https://loops.example.com/api"


def _loops_label_values() -> list[str]:
    return [
        value
        for metric in REGISTRY.collect()
        if metric.name.startswith("egress_api_")
        for sample in metric.samples
        if sample.labels.get("domain") == "loops"
        for value in sample.labels.values()
    ]


def _get(api_key: str, path: str, *, key_check: bool = False) -> int:
    return loops_request("GET", path, api_key=api_key, source="test", timeout=5, key_check=key_check).status_code


@override_settings(MESSAGING_LOOPS_API_URL=_BASE_URL)
class TestLoopsTransport(SimpleTestCase):
    def test_two_messages_record_under_one_endpoint_and_the_key_only_as_a_fingerprint(self) -> None:
        api_key = f"fake-loops-{uuid.uuid4().hex}"
        with responses.RequestsMock() as loops:
            loops.add(responses.GET, f"{_BASE_URL}/v1/email-messages/msg-a", json={})
            loops.add(responses.GET, f"{_BASE_URL}/v1/email-messages/msg-b", json={})

            _get(api_key, "/v1/email-messages/msg-a")
            _get(api_key, "/v1/email-messages/msg-b")

        labels = {
            "domain": "loops",
            "scope": scope_fingerprint(api_key),
            "method": "GET",
            "endpoint": "/api/v1/email-messages/{id}",
            "status_code": "200",
            "source": "test",
        }
        assert REGISTRY.get_sample_value("egress_api_requests_total", labels) == 2
        assert api_key not in _loops_label_values()

    @override_settings(LOOPS_EGRESS_PER_MINUTE_BUDGET=1)
    def test_a_spent_key_budget_sheds_the_next_call_for_that_key_only(self) -> None:
        # Fresh keys key fresh budgets, so counters left in the shared test Redis do not leak in.
        api_key = f"fake-loops-{uuid.uuid4().hex}"
        other_key = f"fake-loops-{uuid.uuid4().hex}"
        with responses.RequestsMock() as loops:
            loops.add(responses.GET, f"{_BASE_URL}/v1/lists", json=[])

            _get(api_key, "/v1/lists")
            with self.assertRaises(LoopsEgressBudgetExhausted):
                _get(api_key, "/v1/lists")
            _get(other_key, "/v1/lists")

            assert len(loops.calls) == 2

    @override_settings(LOOPS_EGRESS_PER_MINUTE_BUDGET=1)
    def test_a_key_check_draws_on_no_budget_and_mints_no_scope(self) -> None:
        api_key = f"fake-loops-{uuid.uuid4().hex}"
        with responses.RequestsMock() as loops:
            loops.add(responses.GET, f"{_BASE_URL}/v1/api-key", status=401, json={})

            for _ in range(3):
                _get(api_key, "/v1/api-key", key_check=True)

            assert len(loops.calls) == 3
        assert scope_fingerprint(api_key) not in _loops_label_values()

    @override_settings(MESSAGING_LOOPS_API_URL="http://loops.example.com/api")
    def test_a_key_is_never_sent_without_tls(self) -> None:
        with responses.RequestsMock() as loops, self.assertRaises(ValueError):
            _get(f"fake-loops-{uuid.uuid4().hex}", "/v1/api-key", key_check=True)

        assert len(loops.calls) == 0

    @override_settings(LOOPS_EGRESS_PER_MINUTE_BUDGET=7)
    def test_budget_comes_from_the_setting_it_is_named_after(self) -> None:
        assert resolve_policy(loops_key_budget_key("scope")).limits == ((7, 60.0),)
