from typing import ClassVar

import pytest

import posthog.rate_budgets.policies as policies_module
from posthog.rate_budgets.backends import LimitsBackend
from posthog.rate_budgets.limiter import RateBudgetLimiter
from posthog.rate_budgets.policies import BudgetPolicy, register_policy


@pytest.fixture(autouse=True)
def _restore_registry():
    saved = dict(policies_module._REGISTRY)
    yield
    policies_module._REGISTRY.clear()
    policies_module._REGISTRY.update(saved)


def test_rejects_negative_hold_back() -> None:
    # A negative hold-back lowers the admission cost below n and over-admits the shared budget.
    register_policy("test-engine-hold-back", BudgetPolicy(limits=((10, 3600.0),)))
    limiter = RateBudgetLimiter(LimitsBackend())

    with pytest.raises(ValueError):
        limiter.consume_sync("test-engine-hold-back:scope:1", hold_back=-0.1)


class _BoundPolicy(BudgetPolicy):
    needs_binding: ClassVar[bool] = True


def test_refuses_a_key_whose_policy_needs_its_binding() -> None:
    # An egress key admitted straight on the engine would skip its lanes and its decision metric.
    register_policy("test-engine-bound", _BoundPolicy(limits=((10, 3600.0),)))
    limiter = RateBudgetLimiter(LimitsBackend())

    with pytest.raises(ValueError):
        limiter.consume_sync("test-engine-bound:scope:1")


def test_rejects_a_fractional_period() -> None:
    # The backend counts whole-second windows, so 1.5 s would be enforced as 1 s.
    with pytest.raises(ValueError):
        BudgetPolicy(limits=((1, 1.5),))
