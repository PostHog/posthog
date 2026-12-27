"""Bounded waits and retries around one egress call, for callers that may wait.

The limiter never sleeps, because where a caller may wait depends on its runtime. A web request
must not wait at all. A Celery task can retry later. An import step or a Temporal activity can
wait in place. :class:`PatientCaller` is for the last kind: the caller opts in by building one and
passing the ``sleep`` it may use.

One :meth:`PatientCaller.send` wraps one ``<domain>_request`` call and does what each vendor
client used to hand-roll:

- it waits and sends again when the domain's budget sheds the call;
- it retries a connection that never opened and, when the caller marks its calls safe to resend, a
  transient status (5xx by default) or another failure after the request may have reached the
  vendor, with a capped exponential backoff and full jitter, so workers that failed together do not
  retry together;
- it waits for the vendor's 429, for the time the vendor asks for. When the vendor asks for more
  than the cap, it raises :class:`RequestedWaitTooLong` at once, so the caller or its task retries
  later instead of sending again inside the vendor's window;
- it stops at once when a wait would end past the policy's overall deadline, with
  :class:`WaitPastDeadline`.

It never retries a refused redirect or any other 4xx, and it hands every other response back for
the caller to handle. A request error that leaves it is a :class:`PatientCallFailed` that names
only the error type and the HTTP status, because the original error can hold the URL, a header or
the body.
"""

import time
import random
from collections.abc import Callable
from typing import cast

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from posthog.dataclasses import frozen
from posthog.egress.transport.retry_after import read_retry_after
from posthog.egress.transport.transport import EgressBudgetExhausted

SERVER_ERROR_STATUSES = frozenset(range(500, 600))


def _no_wait() -> float:
    return 0.0


@frozen
class TransientRetries:
    """Retries for a failure that a later attempt can fix.

    A connect timeout or a connection that could not open is always retried, because the request
    never left. A status in ``statuses``, a read timeout, or a connection dropped before the response
    can come after the vendor ran the call, and a retry then repeats a write or spends a paid call
    twice. These are retried only when ``safe_to_resend`` is True. Set it for a caller whose calls are
    reads or carry the vendor's idempotency key.
    """

    max_retries: int = 3
    backoff_base_seconds: float = 1.0
    backoff_cap_seconds: float = 30.0
    statuses: frozenset[int] = SERVER_ERROR_STATUSES
    safe_to_resend: bool = False


@frozen
class RateLimitWaits:
    """Waits for a 429. ``read_wait_seconds`` reads the wait the vendor asks for from the response
    and the current UNIX time. The default reads ``Retry-After``, and a domain whose vendor sends
    its own reset header passes its own reader. A wait over ``max_wait_seconds`` fails the call at
    once, and so does one that a 5xx asks for."""

    max_waits: int = 3
    max_wait_seconds: float = 60.0
    read_wait_seconds: Callable[[requests.Response, float], float | None] = read_retry_after


@frozen
class BudgetWaits:
    """Waits when the domain's egress budget sheds the call. ``wait_seconds`` is the domain's pace
    or admission helper, or a constant for a domain without one."""

    max_waits: int
    wait_seconds: Callable[[], float] = _no_wait


@frozen
class PatiencePolicy:
    """How long one call may take. ``budget=None`` raises the first shed to the caller.

    ``deadline_seconds`` counts from the start of :meth:`PatientCaller.send` or
    :meth:`PatientCaller.admit`. A backoff, a rate-limit wait or a shed wait that would end past it
    is not taken, and the call raises :class:`WaitPastDeadline`. None means no deadline.

    ``max_sends`` caps the sends of one :meth:`PatientCaller.send` across transient retries and
    rate-limit waits together, so a mix of 5xx and 429 answers cannot add the two counts up. None
    lets each count stop on its own.
    """

    transient: TransientRetries = TransientRetries()
    rate_limit: RateLimitWaits = RateLimitWaits()
    budget: BudgetWaits | None = None
    deadline_seconds: float | None = None
    max_sends: int | None = None


def _describe_failure(error_type: type[Exception] | None, status_code: int | None) -> str:
    if status_code is not None:
        return f"HTTP {status_code}"
    if error_type is not None:
        return error_type.__name__
    return "unknown error"


class PatientCallFailed(requests.RequestException):
    """The call failed for good. ``error_type`` is the type of the last request error, and
    ``status_code`` is the last HTTP status. The message names only these two, unless a subclass
    gives its own ``reason``."""

    def __init__(
        self,
        *,
        error_type: type[Exception] | None = None,
        status_code: int | None = None,
        reason: str | None = None,
    ) -> None:
        if reason is None:
            reason = _describe_failure(error_type, status_code)
        super().__init__(f"Egress call failed: {reason}")
        self.error_type = error_type
        self.status_code = status_code


class RequestedWaitTooLong(PatientCallFailed):
    """The vendor asked for a longer wait than ``RateLimitWaits.max_wait_seconds``. A send inside
    that window fails again and spends a wait, so the call stops at once. ``requested_seconds`` is
    the wait the vendor asked for, so the caller can schedule its retry after it."""

    def __init__(self, *, status_code: int, requested_seconds: float) -> None:
        super().__init__(status_code=status_code)
        self.requested_seconds = requested_seconds


class WaitPastDeadline(PatientCallFailed):
    """The next wait would end past ``PatiencePolicy.deadline_seconds``, so the call stops without
    taking it. ``wait_seconds`` is the wait that did not fit. ``error_type`` and ``status_code``
    describe the failure that the wait was for, and both are None for a budget shed."""

    def __init__(
        self, *, wait_seconds: float, error_type: type[Exception] | None = None, status_code: int | None = None
    ) -> None:
        super().__init__(error_type=error_type, status_code=status_code, reason="the next wait passes the deadline")
        self.wait_seconds = wait_seconds


class ResponseTooLarge(Exception):
    """The response body is larger than the caller allows."""


def read_capped_body(response: requests.Response, *, max_bytes: int) -> bytes:
    """Read a body sent with ``stream=True``, and raise :class:`ResponseTooLarge` past ``max_bytes``.

    It reads one byte past the cap, so an oversized body never reaches memory in full. The caller
    closes the response.
    """
    body = response.raw.read(max_bytes + 1, decode_content=True)
    if len(body) > max_bytes:
        raise ResponseTooLarge(f"Response body is larger than {max_bytes} bytes")
    return body


def _was_never_sent(error: requests.RequestException) -> bool:
    if isinstance(error, requests.ConnectTimeout):
        return True
    # requests raises a plain ConnectionError both for a connection that never opened and for one
    # that dropped after the request went out, so only the wrapped urllib3 cause tells them apart.
    cause = error.args[0] if error.args else None
    return (
        isinstance(error, requests.ConnectionError)
        and isinstance(cause, MaxRetryError)
        and isinstance(cause.reason, NewConnectionError)
    )


class PatientCaller:
    """Sends one egress call with the waits and retries of a :class:`PatiencePolicy`.

    ``sleep`` has no default, so every wait is one the caller chose. A caller with a deadline
    passes a ``sleep`` that raises when the wait would pass it. ``before_send`` runs before each
    send, for pacing that the caller owns.

    ``wall_clock`` gives the UNIX time that an HTTP-date is measured against, so it must not be a
    monotonic clock. ``monotonic_clock`` measures ``PatiencePolicy.deadline_seconds``, and
    ``random_fraction`` gives a number in [0, 1) that scales each backoff.
    """

    def __init__(
        self,
        policy: PatiencePolicy,
        *,
        sleep: Callable[[float], None],
        before_send: Callable[[], None] | None = None,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
        random_fraction: Callable[[], float] = random.random,
    ) -> None:
        self._policy = policy
        self._sleep = sleep
        self._before_send = before_send
        self._wall_clock = wall_clock
        self._monotonic_clock = monotonic_clock
        self._random_fraction = random_fraction

    def _deadline_at(self) -> float | None:
        deadline_seconds = self._policy.deadline_seconds
        if deadline_seconds is None:
            return None
        return self._monotonic_clock() + deadline_seconds

    def _wait(
        self,
        seconds: float,
        *,
        deadline_at: float | None,
        error_type: type[Exception] | None = None,
        status_code: int | None = None,
    ) -> None:
        # The deadline is checked even for a zero wait, so a call that used up its time in the last
        # send does not start another one.
        if deadline_at is not None and self._monotonic_clock() + seconds > deadline_at:
            raise WaitPastDeadline(wait_seconds=seconds, error_type=error_type, status_code=status_code)
        if seconds > 0:
            self._sleep(seconds)

    # object, not a type variable: hoglint's orm-independent rule cannot judge a type variable or Any here.
    def admit(self, call: Callable[[], object]) -> object:
        """Run ``call``, and wait and run it again when the egress budget sheds it.

        This is the budget part of :meth:`send` alone, for a caller that wraps a typed client
        rather than one request. The last shed is raised unchanged: it holds no request details.
        A shed wait that would end past the deadline raises :class:`WaitPastDeadline`.
        """
        return self._admit(call, deadline_at=self._deadline_at())

    def _admit(self, call: Callable[[], object], *, deadline_at: float | None) -> object:
        sheds = 0
        while True:
            if self._before_send is not None:
                self._before_send()
            # Pacing and a sleep can both end later than planned, so the deadline is checked again
            # right before the call goes out.
            if deadline_at is not None and self._monotonic_clock() > deadline_at:
                raise WaitPastDeadline(wait_seconds=0.0)
            try:
                return call()
            except EgressBudgetExhausted:
                budget = self._policy.budget
                if budget is None or sheds >= budget.max_waits:
                    raise
                sheds += 1
                self._wait(budget.wait_seconds(), deadline_at=deadline_at)

    def _is_transient_error(self, error: requests.RequestException) -> bool:
        if _was_never_sent(error):
            return True
        if isinstance(error, (requests.Timeout, requests.ConnectionError)):
            return self._policy.transient.safe_to_resend
        return False

    def _backoff_seconds(self, retry: int) -> float:
        transient = self._policy.transient
        capped = min(transient.backoff_base_seconds * 2.0 ** (retry - 1), transient.backoff_cap_seconds)
        return self._random_fraction() * capped

    def _vendor_wait_seconds(self, response: requests.Response, *, fallback: float) -> float:
        rate_limit = self._policy.rate_limit
        asked = rate_limit.read_wait_seconds(response, self._wall_clock())
        if asked is None:
            return fallback
        if asked > rate_limit.max_wait_seconds:
            raise RequestedWaitTooLong(status_code=response.status_code, requested_seconds=asked)
        return asked

    def send(self, request: Callable[[], requests.Response]) -> requests.Response:
        """Send ``request`` until it gives a response the caller must handle, and return it.

        Raises :class:`PatientCallFailed` when a request error is not transient or when the
        retries or rate-limit waits run out, its subclass :class:`RequestedWaitTooLong` when the
        vendor asks for a wait over the cap, :class:`WaitPastDeadline` when a wait would pass the
        deadline, and the domain's ``EgressBudgetExhausted`` when the budget waits run out.
        """
        deadline_at = self._deadline_at()
        transient = self._policy.transient
        rate_limit = self._policy.rate_limit
        max_sends = self._policy.max_sends
        retries = 0
        rate_limit_waits = 0
        sends = 0
        while True:
            # Sheds are retried inside _admit, so each pass of this loop sends exactly once.
            sends += 1
            out_of_sends = max_sends is not None and sends >= max_sends
            error_type: type[Exception] | None = None
            status_code: int | None = None
            gives_up = False
            try:
                response = cast(requests.Response, self._admit(request, deadline_at=deadline_at))
            except PatientCallFailed:
                # WaitPastDeadline from a shed wait is also a RequestException. Raise it unchanged so
                # the caller can catch it and read its wait.
                raise
            except requests.RequestException as error:
                error_type = type(error)
                status_code = error.response.status_code if error.response is not None else None
                gives_up = not self._is_transient_error(error) or retries >= transient.max_retries or out_of_sends

            # The failure and the backoff are raised and taken outside the except block. Inside it, any
            # exception, even one raised from None, keeps the request error as __context__, and that
            # error can hold the URL or an Authorization header.
            if gives_up:
                raise PatientCallFailed(error_type=error_type, status_code=status_code)
            if error_type is not None:
                retries += 1
                self._wait(
                    self._backoff_seconds(retries),
                    deadline_at=deadline_at,
                    error_type=error_type,
                    status_code=status_code,
                )
                continue

            if response.status_code == 429:
                response.close()
                if rate_limit_waits >= rate_limit.max_waits or out_of_sends:
                    raise PatientCallFailed(status_code=429)
                rate_limit_waits += 1
                self._wait(
                    self._vendor_wait_seconds(response, fallback=self._backoff_seconds(rate_limit_waits)),
                    deadline_at=deadline_at,
                    status_code=429,
                )
                continue

            if response.status_code in transient.statuses:
                response.close()
                if not transient.safe_to_resend or retries >= transient.max_retries or out_of_sends:
                    raise PatientCallFailed(status_code=response.status_code)
                retries += 1
                self._wait(
                    self._vendor_wait_seconds(response, fallback=self._backoff_seconds(retries)),
                    deadline_at=deadline_at,
                    status_code=response.status_code,
                )
                continue

            return response
