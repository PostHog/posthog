import base64

from django.test import SimpleTestCase, override_settings

import requests
import responses
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.egress.dataforseo.limiter import dataforseo_account_key
from posthog.egress.dataforseo.transport import DATAFORSEO_API_URL, DataForSEOEgressBudgetExhausted, dataforseo_request
from posthog.egress.limiter.policies import resolve_policy
from posthog.redis import get_client

_PATH = "/v3/serp/google/ai_mode/live/advanced"
_LOGIN = "login@example.com"
_PASSWORD = "dataforseo-test-password"


def _label_values() -> list[str]:
    return [
        value
        for metric in REGISTRY.collect()
        if metric.name.startswith("egress_api_")
        for sample in metric.samples
        if sample.labels.get("domain") == "dataforseo"
        for value in sample.labels.values()
    ]


def _request_count(status_code: str) -> float:
    labels = {
        "domain": "dataforseo",
        "scope": "default",
        "method": "POST",
        "endpoint": _PATH,
        "status_code": status_code,
        "source": "test",
    }
    return REGISTRY.get_sample_value("egress_api_requests_total", labels) or 0


def _post(task: dict) -> requests.Response:
    return dataforseo_request(
        "POST", _PATH, login=_LOGIN, password=_PASSWORD, source="test", timeout=5, json_body=[task]
    )


def _clear_budget() -> None:
    # The per-process fake Redis is shared across tests, so earlier calls would otherwise count against this one.
    for key in get_client().scan_iter(f"*{dataforseo_account_key()}*"):
        get_client().delete(key)


class TestDataForSEOTransport(SimpleTestCase):
    @parameterized.expand(
        [
            ("ok", 200, {}),
            # The fake knows no other URL, so following the redirect would raise.
            ("redirect_is_not_followed", 302, {"Location": "https://example.com/elsewhere"}),
        ]
    )
    def test_request_reaches_dataforseo_with_basic_auth_and_records_on_the_shared_family(
        self, _name: str, status: int, headers: dict[str, str]
    ) -> None:
        _clear_budget()
        before = _request_count(str(status))
        with responses.RequestsMock() as dataforseo:
            dataforseo.add(responses.POST, f"{DATAFORSEO_API_URL}{_PATH}", status=status, headers=headers, json={})

            response = _post({"keyword": "best tools"})

            sent = dataforseo.calls[0].request
        expected_auth = base64.b64encode(f"{_LOGIN}:{_PASSWORD}".encode()).decode()
        assert sent.headers["Authorization"] == f"Basic {expected_auth}"
        assert sent.body == b'[{"keyword": "best tools"}]'
        assert response.status_code == status
        assert _request_count(str(status)) == before + 1
        assert not any(_LOGIN in value or _PASSWORD in value for value in _label_values())

    def test_path_outside_the_versioned_api_is_refused_before_sending(self) -> None:
        with responses.RequestsMock() as dataforseo, self.assertRaises(ValueError):
            dataforseo_request("POST", "@example.com/v3/x", login=_LOGIN, password=_PASSWORD, source="test", timeout=5)

        assert len(dataforseo.calls) == 0

    @override_settings(DATAFORSEO_EGRESS_PER_MINUTE_BUDGET=1)
    def test_a_spent_budget_sheds_the_next_call_before_sending(self) -> None:
        _clear_budget()
        with responses.RequestsMock() as dataforseo:
            dataforseo.add(responses.POST, f"{DATAFORSEO_API_URL}{_PATH}", json={})

            _post({"keyword": "first"})
            with self.assertRaises(DataForSEOEgressBudgetExhausted):
                _post({"keyword": "second"})

            assert len(dataforseo.calls) == 1

    @override_settings(
        DATAFORSEO_EGRESS_PER_MINUTE_BUDGET=7, DATAFORSEO_EGRESS_HOURLY_BUDGET=70, DATAFORSEO_EGRESS_DAILY_BUDGET=700
    )
    def test_budget_comes_from_the_settings_it_is_named_after(self) -> None:
        assert resolve_policy(dataforseo_account_key()).limits == ((7, 60.0), (70, 3600.0), (700, 86400.0))
