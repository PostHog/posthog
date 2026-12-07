"""Per-person and per-project limits on requests that send a provider API key to the provider while they wait."""

import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal

import structlog
from redis.exceptions import RedisError
from rest_framework import status
from rest_framework.exceptions import APIException, Throttled

from posthog.exceptions import Conflict
from posthog.redis import get_client
from posthog.token_bucket import BucketUnavailable, Budget, consume, refund

# These are Redis token buckets rather than DRF throttles, because the DRF throttles follow the global rate limit
# switch, and a self-hosted or local install often runs with it off. The provider call happens either way.
PERSON_BUDGET = Budget(burst=20, per_hour=1200)
PROJECT_BUDGET = Budget(burst=60, per_hour=60)
# A worker that dies mid-import never releases its claim, so the claim expires on its own.
LEGACY_IMPORT_LOCK_SECONDS = 15 * 60
# An import that outlives its claim must not release the claim of the import that started after it expired.
RELEASE_OWN_CLAIM = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

logger = structlog.get_logger(__name__)


class KeyCheckLimitsUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "key_check_limits_unavailable"
    default_detail = "PostHog can't check the import limits right now. Try again in a minute."


def is_sendable_key(key: str) -> bool:
    """A key goes into a request header, where a control character such as a line break splits or breaks the header."""
    return bool(key) and not any(ord(character) < 0x20 or ord(character) == 0x7F for character in key)


def spend_person_key_check(user_id: int | None, team_id: int) -> None:
    # Per project as well, so a key scoped to one project can't use up its owner's budget in another.
    _spend(f"messaging_provider_key_check_rate:user:{user_id}:team:{team_id}", PERSON_BUDGET)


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


@contextmanager
def one_legacy_customerio_import(team_id: int) -> Iterator[None]:
    """The legacy Customer.io import reads every suppression on a web worker while the request waits, so a project
    runs one at a time."""
    key = f"messaging_legacy_customerio_import:{team_id}"
    owner = secrets.token_hex(16)
    try:
        claimed = get_client().set(key, owner, nx=True, ex=LEGACY_IMPORT_LOCK_SECONDS)
    except RedisError as error:
        raise KeyCheckLimitsUnavailable() from error
    if not claimed:
        raise Conflict("A Customer.io import is already running for this project. Wait for it to finish.")
    try:
        yield
    finally:
        try:
            get_client().eval(RELEASE_OWN_CLAIM, 1, key, owner)
        except RedisError:
            logger.warning("messaging_legacy_customerio_import_unlock_failed", team_id=team_id)


def _spend(key: str, budget: Budget) -> None:
    decision = consume(key, budget)
    if isinstance(decision, BucketUnavailable):
        # Without the limits, nothing stops a caller from tying up web workers on provider calls, so the request waits.
        logger.warning("messaging_provider_key_check_budget_unavailable", error=decision.error)
        raise KeyCheckLimitsUnavailable()
    if not decision.allowed:
        raise Throttled(wait=decision.retry_after)
