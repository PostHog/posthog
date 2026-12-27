import uuid
import base64

from django.test import SimpleTestCase, override_settings

import requests
import responses
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.egress.dataforseo.limiter import dataforseo_account_key, dataforseo_project_key
from posthog.egress.dataforseo.transport import (
    DataForSEOEgressBudgetExhausted,
    DataForSEOProjectBudgetExhausted,
    dataforseo_request,
)
from posthog.egress.limiter.policies import Priority, resolve_policy
from posthog.egress.transport.transport import EgressRedirectRefused
from posthog.redis import get_client

_PATH = "/v3/serp/google/ai_mode/live/advanced"
_API_URL = "https://api.dataforseo.com"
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


def _post(task: dict, project_id: str | None = None) -> requests.Response:
    return dataforseo_request(
        "POST",
        _PATH,
        login=_LOGIN,
        password=_PASSWORD,
        source="test",
        timeout=5,
        project_id=project_id or str(uuid.uuid4()),
        json_body=[task],
    )


def _clear_budget() -> None:
    # The per-process fake Redis is shared across tests, so earlier calls would otherwise count against this one.
    for key in get_client().scan_iter(f"*{dataforseo_account_key()}*"):
        get_client().delete(key)


class TestDataForSEOTransport(SimpleTestCase):
    def test_request_reaches_dataforseo_with_basic_auth_and_records_on_the_shared_family(self) -> None:
        status = 200
        _clear_budget()
        before = _request_count(str(status))
        with responses.RequestsMock() as dataforseo:
            dataforseo.add(responses.POST, f"{_API_URL}{_PATH}", status=status, json={})

            response = _post({"keyword": "best tools"})

            sent = dataforseo.calls[0].request
        expected_auth = base64.b64encode(f"{_LOGIN}:{_PASSWORD}".encode()).decode()
        assert sent.headers["Authorization"] == f"Basic {expected_auth}"
        assert sent.body == b'[{"keyword": "best tools"}]'
        assert response.status_code == status
        assert _request_count(str(status)) == before + 1
        assert not any(_LOGIN in value or _PASSWORD in value for value in _label_values())

    def test_a_redirect_is_refused_and_still_recorded(self) -> None:
        _clear_budget()
        before = _request_count("302")
        with responses.RequestsMock() as dataforseo, self.assertRaises(EgressRedirectRefused):
            dataforseo.add(
                responses.POST, f"{_API_URL}{_PATH}", status=302, headers={"Location": "https://example.com/elsewhere"}
            )
            _post({"keyword": "best tools"})
        assert _request_count("302") == before + 1

    @parameterized.expand(
        [
            ("outside_the_versioned_api", "@example.com/v3/x", [{"keyword": "a"}], Priority.BATCH),
            ("batch_task_endpoint", "/v3/serp/google/ai_mode/task_post", [{"keyword": "a"}], Priority.BATCH),
            ("two_tasks_in_one_call", _PATH, [{"keyword": "a"}, {"keyword": "b"}], Priority.BATCH),
            ("pixel_rankings", _PATH, [{"keyword": "a", "calculate_rectangles": True}], Priority.BATCH),
            ("critical_lane", _PATH, [{"keyword": "a"}], Priority.CRITICAL),
        ]
    )
    def test_a_call_the_budget_cannot_count_is_refused_before_sending(
        self, _name: str, path: str, tasks: list, priority: Priority
    ) -> None:
        with responses.RequestsMock() as dataforseo, self.assertRaises(ValueError):
            dataforseo_request(
                "POST",
                path,
                login=_LOGIN,
                password=_PASSWORD,
                source="test",
                timeout=5,
                project_id="1",
                json_body=tasks,
                priority=priority,
            )

        assert len(dataforseo.calls) == 0

    @override_settings(DATAFORSEO_EGRESS_PER_MINUTE_BUDGET=1)
    def test_a_spent_budget_sheds_the_next_call_before_sending(self) -> None:
        _clear_budget()
        with responses.RequestsMock() as dataforseo:
            dataforseo.add(responses.POST, f"{_API_URL}{_PATH}", json={})

            _post({"keyword": "first"})
            with self.assertRaises(DataForSEOEgressBudgetExhausted):
                _post({"keyword": "second"})

            assert len(dataforseo.calls) == 1

    @override_settings(
        DATAFORSEO_EGRESS_PER_MINUTE_BUDGET=7, DATAFORSEO_EGRESS_HOURLY_BUDGET=70, DATAFORSEO_EGRESS_DAILY_BUDGET=700
    )
    def test_budget_comes_from_the_settings_it_is_named_after(self) -> None:
        assert resolve_policy(dataforseo_account_key()).limits == ((7, 60.0), (70, 3600.0), (700, 86400.0))

    @override_settings(DATAFORSEO_EGRESS_PROJECT_DAILY_BUDGET=7)
    def test_a_project_share_is_a_daily_window_of_its_own_setting(self) -> None:
        assert resolve_policy(dataforseo_project_key("42")).limits == ((7, 86400.0),)

    def test_a_session_that_skips_certificate_checks_still_verifies_the_provider(self) -> None:
        _clear_budget()
        session = requests.Session()
        session.verify = False
        with responses.RequestsMock() as dataforseo:
            dataforseo.add(responses.POST, f"{_API_URL}{_PATH}", json={})
            dataforseo_request(
                "POST",
                _PATH,
                login=_LOGIN,
                password=_PASSWORD,
                source="test",
                timeout=5,
                project_id="1",
                session=session,
            )

            assert dataforseo.calls[0].request.req_kwargs["verify"] is True

    @override_settings(DATAFORSEO_EGRESS_PER_MINUTE_BUDGET=1, DATAFORSEO_EGRESS_PROJECT_DAILY_BUDGET=1)
    def test_a_call_the_account_sheds_keeps_the_projects_unit(self) -> None:
        _clear_budget()
        project = str(uuid.uuid4())
        with responses.RequestsMock() as dataforseo:
            dataforseo.add(responses.POST, f"{_API_URL}{_PATH}", json={})
            _post({"keyword": "fills the account's minute"})
            with self.assertRaises(DataForSEOEgressBudgetExhausted) as shed:
                _post({"keyword": "shed by the account"}, project)
            _clear_budget()

            _post({"keyword": "sent on the project's one unit"}, project)

            assert not isinstance(shed.exception, DataForSEOProjectBudgetExhausted)
            assert len(dataforseo.calls) == 2

    @parameterized.expand([("one_call_a_day", 1, 1), ("no_calls_a_day", 0, 0)])
    def test_a_project_past_its_daily_share_sends_nothing_while_others_still_can(
        self, _name: str, daily: int, sent_by_the_project: int
    ) -> None:
        _clear_budget()
        project, other = str(uuid.uuid4()), str(uuid.uuid4())
        with (
            override_settings(DATAFORSEO_EGRESS_PROJECT_DAILY_BUDGET=daily),
            responses.RequestsMock(assert_all_requests_are_fired=False) as dataforseo,
        ):
            dataforseo.add(responses.POST, f"{_API_URL}{_PATH}", json={})

            for _ in range(2):
                try:
                    _post({"keyword": "q"}, project)
                except DataForSEOProjectBudgetExhausted:
                    pass
            sent = len(dataforseo.calls)
            if daily:
                _post({"keyword": "q"}, other)

            assert sent == sent_by_the_project
            assert len(dataforseo.calls) == sent + (1 if daily else 0)
