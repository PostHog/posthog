"""Per-person and per-project limits on requests that send a provider API key to the provider while they wait."""

import secrets
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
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
# Well below the project's budget, so one person can't use up the starts for everyone else.
PERSON_START_BUDGET = Budget(burst=5, per_hour=20)
PROJECT_BUDGET = Budget(burst=60, per_hour=60)
# A worker that dies mid-import never releases its claim, so the claim expires on its own.
CLAIM_SECONDS = 15 * 60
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


def spend_person_key_check(
    user_id: int | None, team_id: int, credential: str, purpose: Literal["domain_check", "start"]
) -> None:
    # Per project and per credential, so a token can't use up its owner's budget in the app or in another project.
    _spend(
        f"messaging_provider_key_check_rate:user:{user_id}:team:{team_id}:{credential}:{purpose}",
        PERSON_START_BUDGET if purpose == "start" else PERSON_BUDGET,
    )


@contextmanager
def project_key_check(
    team_id: int,
    purpose: Literal["domain_check", "start", "domain_setup_start"],
    provider_not_reached: Callable[[Exception], bool],
) -> Iterator[None]:
    """Charge the project for one provider call. When `provider_not_reached` says an error stopped the request on a
    local check, before the provider saw the key, the charge is given back.

    Domain checks, import starts and starts that add sending domains each have their own budget. A domain check only
    needs read access, and a start without domains doesn't need integration access, so neither can stop the imports
    that need more access."""
    key = f"messaging_provider_key_check_rate:team:{team_id}:{purpose}"
    _spend(key, PROJECT_BUDGET)
    try:
        yield
    except Exception as error:
        if provider_not_reached(error):
            refund(key, PROJECT_BUDGET)
        raise


@contextmanager
def one_at_a_time(key: str, busy_message: str) -> Iterator[None]:
    """Hold a claim on `key` while the block runs, and answer 409 when another request holds it."""
    owner = secrets.token_hex(16)
    try:
        claimed = get_client().set(key, owner, nx=True, ex=CLAIM_SECONDS)
    except RedisError as error:
        raise KeyCheckLimitsUnavailable() from error
    if not claimed:
        raise Conflict(busy_message)
    try:
        yield
    finally:
        try:
            get_client().eval(RELEASE_OWN_CLAIM, 1, key, owner)
        except RedisError:
            logger.warning("messaging_provider_import_claim_release_failed", key=key)


def one_import_start(team_id: int, provider: str) -> AbstractContextManager[None]:
    """The active-run check comes before the key check, so two starts at once could both reach the provider. A start
    holds this claim until its run exists, and the second start gets the same 409 an active run gives. The legacy
    Customer.io import holds the same claim while it saves the key, because both write the project's one Customer.io
    key."""
    return one_at_a_time(
        f"messaging_provider_import_start:{team_id}:{provider}",
        "An import from this tool is already starting for this project. Wait for it, then follow its progress.",
    )


def one_legacy_customerio_import(team_id: int) -> AbstractContextManager[None]:
    """The legacy Customer.io import syncs in the request, so a second one would write the same opt-outs twice."""
    return one_at_a_time(
        f"messaging_legacy_customerio_import:{team_id}",
        "A Customer.io import is already running for this project. Wait for it to finish.",
    )


def _spend(key: str, budget: Budget) -> None:
    decision = consume(key, budget)
    if isinstance(decision, BucketUnavailable):
        # Without the limits, nothing stops a caller from tying up web workers on provider calls, so the request waits.
        logger.warning("messaging_provider_key_check_budget_unavailable", error=decision.error)
        raise KeyCheckLimitsUnavailable()
    if not decision.allowed:
        raise Throttled(wait=decision.retry_after)
