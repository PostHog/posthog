"""Per-person and per-project limits on requests that send a provider API key to the provider while they wait."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal

import structlog
from rest_framework.exceptions import Throttled

from posthog.token_bucket import BucketUnavailable, Budget, consume, refund

# These are Redis token buckets rather than DRF throttles, because the DRF throttles follow the global rate limit
# switch, and a self-hosted or local install often runs with it off. The provider call happens either way.
PERSON_BUDGET = Budget(burst=20, per_hour=1200)
PROJECT_BUDGET = Budget(burst=60, per_hour=60)

logger = structlog.get_logger(__name__)


def spend_person_key_check(user_id: int | None) -> None:
    _spend(f"messaging_provider_key_check_rate:user:{user_id}", PERSON_BUDGET)


@contextmanager
def project_key_check(
    team_id: int, purpose: Literal["domain_check", "start"], provider_not_reached: Callable[[Exception], bool]
) -> Iterator[None]:
    """Charge the project for one provider call. When `provider_not_reached` says an error stopped the request on a
    local check, before the provider saw the key, the charge is given back.

    Domain checks and import starts each have their own budget, because a domain check only needs read access, and
    a token with read access must not be able to stop the project's editors from starting imports."""
    key = f"messaging_provider_key_check_rate:team:{team_id}:{purpose}"
    _spend(key, PROJECT_BUDGET)
    try:
        yield
    except Exception as error:
        if provider_not_reached(error):
            refund(key, PROJECT_BUDGET)
        raise


def _spend(key: str, budget: Budget) -> None:
    decision = consume(key, budget)
    if isinstance(decision, BucketUnavailable):
        # Failing open keeps imports working through a Redis outage. The provider's own rate limit still applies.
        logger.warning("messaging_provider_key_check_budget_unavailable", error=decision.error)
        return
    if not decision.allowed:
        raise Throttled(wait=decision.retry_after)
