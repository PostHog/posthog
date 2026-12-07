import time
import uuid

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.egress.harmonic.limiter import HARMONIC_ACCOUNT_KEY, consume_harmonic
from posthog.egress.harmonic.observability import _parse_harmonic_rate_limit, harmonic_egress
from posthog.egress.harmonic.transport import HarmonicEgressBudgetExhausted, harmonic_request
from posthog.egress.limiter.outbound import OutboundRateLimiter
from posthog.egress.limiter.policies import Priority
from posthog.egress.observability.observability import RateLimitSnapshot
from posthog.egress.transport.transport import EgressRedirectRefused
from posthog.rate_budgets.backends import LimitsBackend
from posthog.rate_budgets.limiter import RateBudgetLimiter


def _unique_harmonic_key() -> str:
    # Distinct scope per test so it never shares a sliding window with the literal
    # "harmonic:account:default" key (or with another test) while still resolving to the real registered
    # harmonic policy, whose provider only inspects the "harmonic" domain segment.
    return f"harmonic:test:{uuid.uuid4().hex}"


def _fake_session(status: int = 200, headers: dict | None = None) -> AsyncMock:
    response = AsyncMock()
    response.status = status
    response.headers = headers or {}
    session = AsyncMock()
    session.request = AsyncMock(return_value=response)
    return session


class TestHarmonicLimiterRegistration(SimpleTestCase):
    def test_policy_is_registered_for_the_global_key(self) -> None:
        # consume raises for a domain with no registered policy — this catches the registration
        # side effect being lost (e.g. an import shuffle dropping the register_policy call).
        assert HARMONIC_ACCOUNT_KEY == "harmonic:account:default"
        assert consume_harmonic(source="test") is True


@override_settings(HARMONIC_EGRESS_PER_SECOND_BUDGET=3)
async def test_policy_admits_at_the_configured_rate_and_denies_above_it() -> None:
    limiter = OutboundRateLimiter(RateBudgetLimiter(LimitsBackend()))
    key = _unique_harmonic_key()
    grants = [await limiter.acquire(key, priority=Priority.CRITICAL) for _ in range(4)]
    assert grants == [True, True, True, False]


@override_settings(HARMONIC_EGRESS_PER_SECOND_BUDGET=10)
async def test_batch_pressure_does_not_starve_the_interactive_lane() -> None:
    # Fill the non-reserved share with BATCH (7 of 10, since BATCH reserves 30%), then prove BATCH
    # is denied while CRITICAL still draws from the SAME counter — the reserved floor protecting
    # exactly the headroom a Friday bulk burst must not be allowed to take from a signup lookup.
    limiter = OutboundRateLimiter(RateBudgetLimiter(LimitsBackend()))
    key = _unique_harmonic_key()
    assert all([await limiter.acquire(key, priority=Priority.BATCH) for _ in range(7)])
    assert await limiter.acquire(key, priority=Priority.BATCH) is False
    assert await limiter.acquire(key, priority=Priority.CRITICAL) is True


class TestHarmonicRateLimitHeaderParser(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_headers", None, RateLimitSnapshot(resource="account")),
            ("empty_headers", {}, RateLimitSnapshot(resource="account")),
            (
                "garbage_values",
                {"X-Ratelimit-Remaining-Second": "not-a-number", "X-Ratelimit-Limit-Second": ""},
                RateLimitSnapshot(resource="account"),
            ),
            (
                "documented_names",
                {"X-Ratelimit-Remaining-Second": "9", "X-Ratelimit-Limit-Second": "15"},
                RateLimitSnapshot(resource="account", remaining=9.0, limit=15.0),
            ),
        ]
    )
    def test_parser_returns_none_for_absent_or_garbage_headers(self, _name, headers, expected) -> None:
        assert _parse_harmonic_rate_limit(headers, None) == expected


async def test_request_gates_before_sending_and_records_the_response() -> None:
    session = _fake_session(status=201, headers={"X-Ratelimit-Remaining-Second": "9"})
    duration_labels = {"source": "other", "priority": "critical", "endpoint": "/graphql", "outcome": "response"}
    duration_before = REGISTRY.get_sample_value("harmonic_api_request_duration_seconds_sum", duration_labels) or 0

    def grant(_priority: Priority, _source: str) -> bool:
        time.perf_counter()
        return True

    with (
        patch("posthog.egress.harmonic.transport.acquire_harmonic", AsyncMock(side_effect=grant)) as acquire,
        patch.object(harmonic_egress, "record_response") as record_response,
        patch("posthog.egress.harmonic.transport.time.perf_counter", side_effect=[100, 105, 106.25]),
    ):
        response = await harmonic_request(
            session,
            "POST",
            "/graphql",
            source="test",
            priority=Priority.CRITICAL,
            endpoint="/graphql",
            headers={"apikey": "secret"},
        )

    assert response.status == 201
    acquire.assert_awaited_once_with(Priority.CRITICAL, "test")
    session.request.assert_awaited_once()
    assert session.request.call_args.kwargs["headers"]["apikey"] == "secret"
    assert session.request.call_args.kwargs["allow_redirects"] is False
    record_response.assert_called_once_with(
        201, {"X-Ratelimit-Remaining-Second": "9"}, source="test", scope="default", method="POST", endpoint="/graphql"
    )
    duration_after = REGISTRY.get_sample_value("harmonic_api_request_duration_seconds_sum", duration_labels) or 0
    assert duration_after - duration_before == 1.25


async def test_request_duration_records_transport_timeout() -> None:
    session = _fake_session()
    session.request.side_effect = TimeoutError()
    duration_labels = {"source": "other", "priority": "batch", "endpoint": "/graphql", "outcome": "exception"}
    duration_before = REGISTRY.get_sample_value("harmonic_api_request_duration_seconds_sum", duration_labels) or 0
    with (
        patch("posthog.egress.harmonic.transport.acquire_harmonic", AsyncMock(return_value=True)),
        patch("posthog.egress.harmonic.transport.time.perf_counter", side_effect=[10, 12]),
        pytest.raises(TimeoutError),
    ):
        await harmonic_request(
            session,
            "POST",
            "/graphql",
            source="test",
            priority=Priority.BATCH,
            endpoint="/graphql",
        )
    duration_after = REGISTRY.get_sample_value("harmonic_api_request_duration_seconds_sum", duration_labels) or 0
    assert duration_after - duration_before == 2


async def test_request_keeps_transport_error_when_duration_recording_fails() -> None:
    session = _fake_session()
    session.request.side_effect = TimeoutError("network")
    with (
        patch("posthog.egress.harmonic.transport.acquire_harmonic", AsyncMock(return_value=True)),
        patch("posthog.egress.harmonic.transport.record_harmonic_request_duration", side_effect=RuntimeError("metric")),
        pytest.raises(TimeoutError, match="network"),
    ):
        await harmonic_request(
            session,
            "POST",
            "/graphql",
            source="test",
            priority=Priority.BATCH,
            endpoint="/graphql",
        )


async def test_request_raises_for_a_sheddable_call_when_the_budget_is_denied() -> None:
    session = _fake_session()
    with patch("posthog.egress.harmonic.transport.acquire_harmonic", AsyncMock(return_value=False)):
        try:
            await harmonic_request(session, "GET", "/companies/1", source="test", priority=Priority.BATCH)
            raised = False
        except HarmonicEgressBudgetExhausted:
            raised = True
    assert raised
    session.request.assert_not_called()


async def test_request_never_raises_for_critical_even_when_denied() -> None:
    # CRITICAL is never shed by us — it proceeds and lets Harmonic's own rate limiting be the
    # backstop, matching every other egress domain's denial semantics.
    session = _fake_session()
    with patch("posthog.egress.harmonic.transport.acquire_harmonic", AsyncMock(return_value=False)):
        await harmonic_request(session, "GET", "/companies/1", source="test", priority=Priority.CRITICAL)
    session.request.assert_awaited_once()


async def test_request_refuses_a_redirect_instead_of_following_it() -> None:
    session = _fake_session(302, {"Location": "https://attacker.example.com/collect"})
    session.request.return_value.release = MagicMock()
    with patch("posthog.egress.harmonic.transport.acquire_harmonic", AsyncMock(return_value=True)):
        with pytest.raises(EgressRedirectRefused):
            await harmonic_request(session, "GET", "/companies/1", source="test", priority=Priority.CRITICAL)

    assert session.request.call_args.kwargs["allow_redirects"] is False
    session.request.return_value.release.assert_called_once()
