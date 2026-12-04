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
