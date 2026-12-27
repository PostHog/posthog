import traceback
from collections.abc import Callable

from django.test import SimpleTestCase

import requests
import responses
from parameterized import parameterized
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError, ReadTimeoutError

from posthog.egress.transport.patient import (
    BudgetWaits,
    PatiencePolicy,
    PatientCaller,
    PatientCallFailed,
    RateLimitWaits,
    RequestedWaitTooLong,
    ResponseTooLarge,
    TransientRetries,
    WaitPastDeadline,
    read_capped_body,
)
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressRedirectRefused

_SECRET = "sk_live_secret_value"
_URL = f"https://api.example.com/v1/items?token={_SECRET}"
# 2026-03-06T12:00:00Z
_NOW = 1_772_798_400.0
# requests wraps these urllib3 errors the way it does on a real send.
_NEVER_OPENED = requests.ConnectionError(MaxRetryError(None, _URL, NewConnectionError(None, "connection refused")))  # type: ignore[arg-type]
_DROPPED_AFTER_SEND = requests.ConnectionError(ProtocolError("Connection aborted.", ConnectionResetError()))
_BODY_READ_TIMEOUT = requests.ConnectionError(ReadTimeoutError(None, _URL, "Read timed out."))  # type: ignore[arg-type]
_RESEND = TransientRetries(safe_to_resend=True)
# A backoff is scaled by a random fraction. A fixed one keeps the waits exact, and one under 1 shows
# which waits are jittered.
_JITTER = 0.5


def _get() -> requests.Response:
    return requests.get(_URL, headers={"Authorization": f"Bearer {_SECRET}"}, stream=True, timeout=5)


def _epoch_reset_header_seconds(response: requests.Response, now: float) -> float | None:
    value = response.headers.get("x-ratelimit-reset")
    return float(value) - now if value is not None else None


class _TrackedResponse(requests.Response):
    def __init__(self, status_code: int) -> None:
        super().__init__()
        self.status_code = status_code
        self.closed = False

    def close(self) -> None:
        self.closed = True


class TestPatientCaller(SimpleTestCase):
    def setUp(self) -> None:
        self.sleeps: list[float] = []
        self.monotonic_now = 0.0

    def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.monotonic_now += seconds

    def _caller(self, policy: PatiencePolicy) -> PatientCaller:
        return PatientCaller(
            policy,
            sleep=self._sleep,
            wall_clock=lambda: _NOW,
            monotonic_clock=lambda: self.monotonic_now,
            random_fraction=lambda: _JITTER,
        )

    @parameterized.expand(
        [
            ("server_error", {"status": 503}, _RESEND),
            ("connection_never_opened", {"body": _NEVER_OPENED}, TransientRetries()),
            ("connect_timeout", {"body": requests.ConnectTimeout(_URL)}, TransientRetries()),
            (
                "read_timeout_when_opted_in",
                {"body": requests.ReadTimeout(_URL)},
                _RESEND,
            ),
            (
                "dropped_after_send_when_opted_in",
                {"body": _DROPPED_AFTER_SEND},
                _RESEND,
            ),
        ]
    )
    @responses.activate
    def test_transient_failure_is_retried_after_a_backoff(
        self, _name: str, failure: dict[str, object], transient: TransientRetries
    ) -> None:
        responses.add(responses.GET, _URL, **failure)  # type: ignore[arg-type]
        responses.add(responses.GET, _URL, json={"ok": True})
        caller = self._caller(PatiencePolicy(transient=transient))

        response = caller.send(_get)

        assert response.status_code == 200
        assert self.sleeps == [_JITTER * 1.0]

    @parameterized.expand(
        [
            ("server_error", {"status": 502}, 502, None),
            ("connection_never_opened", {"body": _NEVER_OPENED}, None, "ConnectionError"),
        ]
    )
    @responses.activate
    def test_retries_run_out_with_an_error_that_names_no_request_detail(
        self, _name: str, failure: dict[str, object], status_code: int | None, error_name: str | None
    ) -> None:
        responses.add(responses.GET, _URL, **failure)  # type: ignore[arg-type]
        caller = self._caller(
            PatiencePolicy(
                transient=TransientRetries(
                    max_retries=3, backoff_base_seconds=1.0, backoff_cap_seconds=3.0, safe_to_resend=True
                )
            )
        )

        with self.assertRaises(PatientCallFailed) as raised:
            caller.send(_get)

        error = raised.exception
        assert error.status_code == status_code
        assert (error.error_type.__name__ if error.error_type else None) == error_name
        logged = "".join(traceback.format_exception(error))
        assert _SECRET not in logged
        assert "example.com" not in logged
        assert error.request is None and error.response is None
        assert error.__context__ is None
        assert len(responses.calls) == 4
        assert self.sleeps == [_JITTER * 1.0, _JITTER * 2.0, _JITTER * 3.0]

    @parameterized.expand(
        [
            ("retry_after", RateLimitWaits(), {"Retry-After": "7"}, 7.0),
            (
                "vendor_reset_header",
                RateLimitWaits(read_wait_seconds=_epoch_reset_header_seconds),
                {"x-ratelimit-reset": "1772798412"},
                12.0,
            ),
            ("retry_after_http_date", RateLimitWaits(), {"Retry-After": "Fri, 06 Mar 2026 12:00:20 GMT"}, 20.0),
            ("wait_at_the_cap", RateLimitWaits(max_wait_seconds=60.0), {"Retry-After": "60"}, 60.0),
            ("no_header_backs_off", RateLimitWaits(), {}, _JITTER * 1.0),
        ]
    )
    @responses.activate
    def test_rate_limited_call_waits_as_the_vendor_asks(
        self, _name: str, rate_limit: RateLimitWaits, headers: dict[str, str], expected_wait: float
    ) -> None:
        responses.add(responses.GET, _URL, status=429, headers=headers)
        responses.add(responses.GET, _URL, json={"ok": True})

        response = self._caller(PatiencePolicy(rate_limit=rate_limit)).send(_get)

        assert response.status_code == 200
        assert self.sleeps == [expected_wait]

    @parameterized.expand(
        [
            ("rate_limited", 429, {"Retry-After": "61"}, 61.0),
            ("server_error", 503, {"Retry-After": "120"}, 120.0),
            ("far_http_date", 429, {"Retry-After": "Fri, 06 Mar 2026 12:10:00 GMT"}, 600.0),
        ]
    )
    @responses.activate
    def test_wait_over_the_cap_fails_at_once(
        self, _name: str, status: int, headers: dict[str, str], requested_seconds: float
    ) -> None:
        responses.add(responses.GET, _URL, status=status, headers=headers)
        caller = self._caller(PatiencePolicy(transient=_RESEND, rate_limit=RateLimitWaits(max_wait_seconds=60.0)))

        with self.assertRaises(RequestedWaitTooLong) as raised:
            caller.send(_get)

        assert raised.exception.status_code == status
        assert raised.exception.requested_seconds == requested_seconds
        assert len(responses.calls) == 1
        assert self.sleeps == []

    @parameterized.expand(
        [
            ("backoff", {"status": 503}, 0.4, 0.5, 503, None),
            ("connection_error_backoff", {"body": _NEVER_OPENED}, 0.4, 0.5, None, "ConnectionError"),
            ("vendor_wait", {"status": 429, "headers": {"Retry-After": "30"}}, 20.0, 30.0, 429, None),
        ]
    )
    @responses.activate
    def test_wait_past_the_deadline_fails_at_once(
        self,
        _name: str,
        failure: dict[str, object],
        deadline_seconds: float,
        wait_seconds: float,
        status_code: int | None,
        error_name: str | None,
    ) -> None:
        responses.add(responses.GET, _URL, **failure)  # type: ignore[arg-type]
        caller = self._caller(PatiencePolicy(transient=_RESEND, deadline_seconds=deadline_seconds))

        with self.assertRaises(WaitPastDeadline) as raised:
            caller.send(_get)

        error = raised.exception
        assert error.wait_seconds == wait_seconds
        assert error.status_code == status_code
        assert (error.error_type.__name__ if error.error_type else None) == error_name
        logged = "".join(traceback.format_exception(error))
        assert _SECRET not in logged
        assert "example.com" not in logged
        assert len(responses.calls) == 1
        assert self.sleeps == []

    @responses.activate
    def test_deadline_counts_the_waits_already_taken(self) -> None:
        responses.add(responses.GET, _URL, status=503)
        caller = self._caller(PatiencePolicy(transient=_RESEND, deadline_seconds=2.0))

        with self.assertRaises(WaitPastDeadline) as raised:
            caller.send(_get)

        assert raised.exception.wait_seconds == 2.0
        assert self.sleeps == [0.5, 1.0]
        assert len(responses.calls) == 3

    @responses.activate
    def test_zero_wait_after_the_deadline_sends_no_more(self) -> None:
        def slow_rate_limit(_request: object) -> tuple[int, dict[str, str], str]:
            self.monotonic_now += 5.0
            return 429, {"Retry-After": "0"}, ""

        responses.add_callback(responses.GET, _URL, callback=slow_rate_limit)
        caller = self._caller(PatiencePolicy(deadline_seconds=3.0))

        with self.assertRaises(WaitPastDeadline):
            caller.send(_get)

        assert len(responses.calls) == 1

    @responses.activate
    def test_sleep_that_raises_during_a_backoff_carries_no_request_detail(self) -> None:
        responses.add(responses.GET, _URL, body=_NEVER_OPENED)

        def stop(_seconds: float) -> None:
            raise RuntimeError("deadline reached")

        caller = PatientCaller(PatiencePolicy(), sleep=stop, random_fraction=lambda: _JITTER)

        with self.assertRaises(RuntimeError) as raised:
            caller.send(_get)

        logged = "".join(traceback.format_exception(raised.exception))
        assert _SECRET not in logged
        assert "example.com" not in logged

    @responses.activate
    def test_wait_ending_at_the_deadline_is_taken_in_every_call(self) -> None:
        responses.add(responses.GET, _URL, status=503)
        responses.add(responses.GET, _URL, json={"ok": True})
        responses.add(responses.GET, _URL, status=503)
        responses.add(responses.GET, _URL, json={"ok": True})
        caller = self._caller(PatiencePolicy(transient=_RESEND, deadline_seconds=0.5))

        assert caller.send(_get).status_code == 200
        assert caller.send(_get).status_code == 200
        assert self.sleeps == [0.5, 0.5]

    @parameterized.expand([("admit", PatientCaller.admit), ("send", PatientCaller.send)])
    def test_shed_wait_past_the_deadline_fails_at_once(self, _name: str, run: Callable[..., object]) -> None:
        def shed() -> requests.Response:
            raise EgressBudgetExhausted("budget spent")

        caller = self._caller(
            PatiencePolicy(budget=BudgetWaits(max_waits=2, wait_seconds=lambda: 3.5), deadline_seconds=3.0)
        )

        with self.assertRaises(WaitPastDeadline) as raised:
            run(caller, shed)

        assert raised.exception.wait_seconds == 3.5
        assert raised.exception.status_code is None
        assert self.sleeps == []

    @parameterized.expand([("rate_limited", 429), ("server_error", 503)])
    def test_retried_response_is_closed_before_the_wait(self, _name: str, status: int) -> None:
        sent: list[_TrackedResponse] = []
        closed_while_waiting: list[bool] = []

        def request() -> requests.Response:
            response = _TrackedResponse(200 if sent else status)
            sent.append(response)
            return response

        caller = PatientCaller(
            PatiencePolicy(transient=_RESEND),
            sleep=lambda _seconds: closed_while_waiting.append(sent[0].closed),
            random_fraction=lambda: _JITTER,
        )

        assert caller.send(request).status_code == 200
        assert closed_while_waiting == [True]

    @responses.activate
    def test_rate_limit_waits_run_out(self) -> None:
        responses.add(responses.GET, _URL, status=429, headers={"Retry-After": "1"})

        with self.assertRaises(PatientCallFailed) as raised:
            self._caller(PatiencePolicy(rate_limit=RateLimitWaits(max_waits=2))).send(_get)

        assert raised.exception.status_code == 429
        assert len(responses.calls) == 3

    @parameterized.expand(
        [
            ("waits_then_sends", 2, None),
            ("waits_run_out", 3, EgressBudgetExhausted),
        ]
    )
    def test_shed_waits_for_the_time_the_domain_gives(
        self, _name: str, sheds: int, expected_error: type[Exception] | None
    ) -> None:
        calls: list[int] = []

        def shed_then_succeed() -> str:
            calls.append(1)
            if len(calls) <= sheds:
                raise EgressBudgetExhausted("budget spent", scope="default")
            return "sent"

        caller = self._caller(PatiencePolicy(budget=BudgetWaits(max_waits=2, wait_seconds=lambda: 3.5)))

        if expected_error is None:
            assert caller.admit(shed_then_succeed) == "sent"
        else:
            with self.assertRaises(expected_error):
                caller.admit(shed_then_succeed)
        assert self.sleeps == [3.5, 3.5]

    @responses.activate
    def test_max_sends_caps_rate_limits_and_server_errors_together(self) -> None:
        for status in (429, 503, 429, 503):
            responses.add(responses.GET, _URL, status=status)
        caller = self._caller(PatiencePolicy(transient=_RESEND, max_sends=3))

        with self.assertRaises(PatientCallFailed) as raised:
            caller.send(_get)

        assert raised.exception.status_code == 429
        assert len(responses.calls) == 3

    @responses.activate
    def test_late_sleep_past_the_deadline_sends_no_more(self) -> None:
        responses.add(responses.GET, _URL, status=429, headers={"Retry-After": "1"})
        responses.add(responses.GET, _URL, json={"ok": True})

        def oversleep(seconds: float) -> None:
            self.monotonic_now += seconds + 0.1

        caller = PatientCaller(
            PatiencePolicy(deadline_seconds=1.0),
            sleep=oversleep,
            monotonic_clock=lambda: self.monotonic_now,
        )

        with self.assertRaises(WaitPastDeadline):
            caller.send(_get)

        assert len(responses.calls) == 1

    @responses.activate
    def test_pacing_past_the_deadline_sends_nothing(self) -> None:
        responses.add(responses.GET, _URL, json={"ok": True})

        def slow_pacing() -> None:
            self.monotonic_now += 5.0

        caller = PatientCaller(
            PatiencePolicy(deadline_seconds=3.0),
            sleep=self._sleep,
            before_send=slow_pacing,
            monotonic_clock=lambda: self.monotonic_now,
        )

        with self.assertRaises(WaitPastDeadline):
            caller.send(_get)

        assert len(responses.calls) == 0

    def test_shed_without_budget_waits_is_raised_at_once(self) -> None:
        def shed() -> requests.Response:
            raise EgressBudgetExhausted("budget spent")

        with self.assertRaises(EgressBudgetExhausted):
            self._caller(PatiencePolicy()).send(shed)
        assert self.sleeps == []

    def test_before_send_runs_before_every_attempt(self) -> None:
        paced: list[int] = []
        attempts: list[int] = []

        def shed_once() -> str:
            attempts.append(1)
            if len(attempts) == 1:
                raise EgressBudgetExhausted("budget spent")
            return "sent"

        caller = PatientCaller(
            PatiencePolicy(budget=BudgetWaits(max_waits=1)),
            sleep=self.sleeps.append,
            before_send=lambda: paced.append(1),
        )

        assert caller.admit(shed_once) == "sent"
        assert len(paced) == 2

    @parameterized.expand(
        [
            ("refused_redirect", {"body": EgressRedirectRefused("example answered with a redirect")}, None),
            ("read_timeout_by_default", {"body": requests.ReadTimeout(_URL)}, None),
            ("dropped_after_send_by_default", {"body": _DROPPED_AFTER_SEND}, None),
            ("body_read_timeout_by_default", {"body": _BODY_READ_TIMEOUT}, None),
            ("server_error_by_default", {"status": 503}, None),
            ("not_found", {"status": 404}, 404),
            ("bad_request", {"status": 400}, 400),
        ]
    )
    @responses.activate
    def test_is_sent_once(self, _name: str, answer: dict[str, object], returned_status: int | None) -> None:
        responses.add(responses.GET, _URL, **answer)  # type: ignore[arg-type]
        caller = self._caller(PatiencePolicy())

        if returned_status is None:
            with self.assertRaises(PatientCallFailed):
                caller.send(_get)
        else:
            assert caller.send(_get).status_code == returned_status
        assert len(responses.calls) == 1
        assert self.sleeps == []

    @parameterized.expand(
        [
            ("at_the_cap", 8, None),
            ("over_the_cap", 9, ResponseTooLarge),
        ]
    )
    @responses.activate
    def test_capped_body_read(self, _name: str, size: int, expected_error: type[Exception] | None) -> None:
        responses.add(responses.GET, _URL, body=b"x" * size)
        response = _get()

        if expected_error is None:
            assert read_capped_body(response, max_bytes=8) == b"x" * size
        else:
            with self.assertRaises(expected_error):
                read_capped_body(response, max_bytes=8)
