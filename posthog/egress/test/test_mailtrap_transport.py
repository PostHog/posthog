import io
import uuid

from django.test import SimpleTestCase, override_settings

import requests
import responses
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.egress.limiter.policies import Priority, resolve_policy
from posthog.egress.mailtrap.limiter import mailtrap_budget_key
from posthog.egress.mailtrap.transport import MailtrapEgressBudgetExhausted, mailtrap_request, mailtrap_token_scope

_TOKEN = "invented0mailtrap0token0value000"
_HOST = "https://mailtrap.io"


def _mailtrap_label_values() -> list[str]:
    return [
        value
        for metric in REGISTRY.collect()
        if metric.name.startswith("egress_api_")
        for sample in metric.samples
        if sample.labels.get("domain") == "mailtrap"
        for value in sample.labels.values()
    ]


def _request_count(scope: str, status_code: str, endpoint: str = "/api/suppressions") -> float:
    labels = {
        "domain": "mailtrap",
        "scope": scope,
        "method": "GET",
        "endpoint": endpoint,
        "status_code": status_code,
        "source": "test",
    }
    return REGISTRY.get_sample_value("egress_api_requests_total", labels) or 0


def _get(path: str, account: str | None, token: str = _TOKEN, stream: bool = False) -> requests.Response:
    scope = mailtrap_token_scope(token, account)
    return mailtrap_request(
        "GET", path, api_token=token, source="test", scope=scope, timeout=5, priority=Priority.BATCH, stream=stream
    )


class _CountingBody(io.RawIOBase):
    def __init__(self, size: int) -> None:
        self.remaining = size
        self.bytes_read = 0

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
        count = min(len(buffer), self.remaining)
        buffer[:count] = b"x" * count
        self.remaining -= count
        self.bytes_read += count
        return count


class TestMailtrapTransport(SimpleTestCase):
    @parameterized.expand(
        [
            ("ok", 200, {}),
            ("rate_limited", 429, {}),
            ("redirect_is_not_followed", 302, {"Location": "https://example.com/elsewhere"}),
        ]
    )
    def test_request_sends_the_token_and_records_it_nowhere(
        self, _name: str, status: int, headers: dict[str, str]
    ) -> None:
        scope = str(uuid.uuid4().int % 10**9)
        before = _request_count(scope, str(status))
        with responses.RequestsMock() as mailtrap:
            mailtrap.add(responses.GET, f"{_HOST}/api/suppressions", status=status, headers=headers, json=[])

            response = _get("/api/suppressions", scope)

            sent = mailtrap.calls[0].request
        assert sent.headers["Api-Token"] == _TOKEN
        assert response.status_code == status
        assert _request_count(scope, str(status)) == before + 1
        assert not any(_TOKEN in value for value in _mailtrap_label_values())

    def test_calls_before_the_account_is_known_share_one_metric_scope(self) -> None:
        tokens = [uuid.uuid4().hex for _ in range(2)]
        before = _request_count("token", "401", "/api/accounts")
        with responses.RequestsMock() as mailtrap:
            mailtrap.add(responses.GET, f"{_HOST}/api/accounts", status=401)

            for token in tokens:
                mailtrap_request(
                    "GET", "/api/accounts", api_token=token, source="test", scope=mailtrap_token_scope(token), timeout=5
                )

        # A series per made-up token would grow the metrics without limit.
        assert _request_count("token", "401", "/api/accounts") == before + 2
        assert not any(mailtrap_token_scope(token) in value for token in tokens for value in _mailtrap_label_values())

    @parameterized.expand(
        [
            ("relative", "api/contacts"),
            ("other_host", "@example.com/api/contacts"),
            ("no_api", "/contacts"),
            ("dot_segment", "/api/../login"),
            ("dot_segment_into_another_budget", "/api/domains/../suppressions"),
            ("encoded_dot_segment", "/api/domains/%2e%2e/suppressions"),
            ("current_segment", "/api/./contacts"),
            ("empty_segment", "/api//contacts"),
            ("query", "/api/contacts?status=subscribed"),
        ]
    )
    def test_a_path_outside_the_account_api_is_refused_before_sending(self, _name: str, path: str) -> None:
        with responses.RequestsMock() as mailtrap, self.assertRaises(ValueError):
            _get(path, "1")

        assert len(mailtrap.calls) == 0

    def test_a_redirect_comes_back_with_its_body_unread(self) -> None:
        body = _CountingBody(10 * 1024 * 1024)
        with responses.RequestsMock() as mailtrap:
            mailtrap.add(
                responses.GET,
                f"{_HOST}/api/suppressions",
                status=302,
                headers={"Location": f"{_HOST}/api/contacts"},
                body=io.BufferedReader(body),
            )

            response = _get("/api/suppressions", str(uuid.uuid4().int % 10**9), stream=True)

            assert len(mailtrap.calls) == 1
        assert (response.status_code, body.bytes_read) == (302, 0)

    @override_settings(MAILTRAP_EGRESS_SUPPRESSIONS_PER_MINUTE_BUDGET=1)
    def test_a_spent_suppressions_budget_sheds_only_that_api_in_that_account(self) -> None:
        account, other_account = (str(uuid.uuid4().int % 10**9) for _ in range(2))
        with responses.RequestsMock() as mailtrap:
            mailtrap.add(responses.GET, f"{_HOST}/api/suppressions", json=[])
            mailtrap.add(responses.GET, f"{_HOST}/api/contacts", json={"data": []})

            _get("/api/suppressions", account)
            with self.assertRaises(MailtrapEgressBudgetExhausted):
                _get("/api/suppressions", account)
            _get("/api/contacts", account)
            _get("/api/suppressions", other_account)

            assert len(mailtrap.calls) == 3

    @override_settings(MAILTRAP_EGRESS_PER_10_SECONDS_BUDGET=2, MAILTRAP_EGRESS_CONTACTS_PER_MINUTE_BUDGET=100)
    def test_a_contacts_read_also_spends_the_tokens_general_budget(self) -> None:
        account, token = str(uuid.uuid4().int % 10**9), uuid.uuid4().hex
        with responses.RequestsMock() as mailtrap:
            mailtrap.add(responses.GET, f"{_HOST}/api/contacts", json={"data": []})

            _get("/api/contacts", account, token)
            _get("/api/contacts", account, token)
            with self.assertRaises(MailtrapEgressBudgetExhausted):
                _get("/api/domains", account, token)

            assert len(mailtrap.calls) == 2

    @override_settings(MAILTRAP_EGRESS_PER_10_SECONDS_BUDGET=1, MAILTRAP_EGRESS_SUPPRESSIONS_PER_MINUTE_BUDGET=2)
    def test_a_call_one_tokens_budget_sheds_leaves_the_accounts_budget_to_other_tokens(self) -> None:
        account, busy_token, other_token = str(uuid.uuid4().int % 10**9), uuid.uuid4().hex, uuid.uuid4().hex
        with responses.RequestsMock() as mailtrap:
            mailtrap.add(responses.GET, f"{_HOST}/api/suppressions", json=[])

            _get("/api/suppressions", account, busy_token)
            with self.assertRaises(MailtrapEgressBudgetExhausted):
                _get("/api/suppressions", account, busy_token)
            _get("/api/suppressions", account, other_token)

            assert len(mailtrap.calls) == 2

    @override_settings(MAILTRAP_EGRESS_PER_10_SECONDS_BUDGET=2)
    def test_a_tokens_calls_share_one_general_budget_before_and_after_its_account_is_known(self) -> None:
        account, token = str(uuid.uuid4().int % 10**9), uuid.uuid4().hex
        with responses.RequestsMock() as mailtrap:
            mailtrap.add(responses.GET, f"{_HOST}/api/accounts", json=[{"id": account}])
            mailtrap.add(responses.GET, f"{_HOST}/api/domains", json={"data": []})

            _get("/api/accounts", None, token)
            _get("/api/domains", account, token)
            # Mailtrap counts both against the token's limit, so a second counter would admit a call Mailtrap refuses.
            with self.assertRaises(MailtrapEgressBudgetExhausted):
                _get("/api/domains", account, token)

            assert len(mailtrap.calls) == 2

    @override_settings(
        MAILTRAP_EGRESS_SUPPRESSIONS_PER_MINUTE_BUDGET=3,
        MAILTRAP_EGRESS_CONTACTS_PER_MINUTE_BUDGET=5,
        MAILTRAP_EGRESS_PER_10_SECONDS_BUDGET=7,
    )
    def test_each_budget_comes_from_the_setting_it_is_named_after(self) -> None:
        paths = ("/api/suppressions", "/api/contacts/lists", "/api/domains")
        scope = mailtrap_token_scope(_TOKEN, "1")
        limits = {path: resolve_policy(mailtrap_budget_key(scope, path)).limits for path in paths}

        assert limits == {
            "/api/suppressions": ((3, 60.0),),
            "/api/contacts/lists": ((5, 60.0),),
            "/api/domains": ((7, 10.0),),
        }
