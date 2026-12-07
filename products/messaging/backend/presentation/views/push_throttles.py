import time
from typing import Any

from rest_framework.throttling import BaseThrottle

from posthog.auth import ProjectSecretAPIKeyAuthentication, WorkloadAccessTokenAuthentication
from posthog.exceptions_capture import capture_exception
from posthog.rate_limit import (
    RATE_LIMIT_EXCEEDED_COUNTER,
    get_route_from_path,
    hashed_personal_api_key_for_throttling,
    is_rate_limit_enabled,
    team_is_allowed_to_bypass_throttle,
)
from posthog.token_bucket import BucketUnavailable, Budget, consume, refund

TRANSACTIONAL_PUSH_SEND_BUDGET = Budget(burst=600, per_hour=20_000)


class TransactionalPushSendThrottle(BaseThrottle):
    """Spends from the caller's bucket and from the project's bucket. Single and batch sends
    share them. Email has its own, so neither spends the other's limit. Each charge is atomic, so sends at the same
    time can't both spend the same tokens."""

    def __init__(self, team_id: int) -> None:
        self.team_id = team_id
        self.retry_after: int | None = None

    def allow_request(self, request: Any, view: Any) -> bool:
        return self.allow_units(request, 1)

    def allow_units(self, request: Any, units: int) -> bool:
        if not is_rate_limit_enabled(round(time.time() / 60)):
            return True
        charged: list[str] = []
        for key in self._bucket_keys(request):
            decision = consume(key, TRANSACTIONAL_PUSH_SEND_BUDGET, cost=units)
            # Matches the other API throttles: a limit that can't be read lets the send through.
            if isinstance(decision, BucketUnavailable):
                continue
            if decision.allowed:
                charged.append(key)
                continue
            if self._bypasses():
                return True
            for spent in charged:
                refund(spent, TRANSACTIONAL_PUSH_SEND_BUDGET, cost=units)
            route = get_route_from_path(request.path)
            RATE_LIMIT_EXCEEDED_COUNTER.labels(
                team_id=self.team_id, scope="transactional_push_send", path=route, route=route
            ).inc()
            self.retry_after = decision.retry_after
            return False
        return True

    def wait(self) -> int | None:
        return self.retry_after

    def _bypasses(self) -> bool:
        try:
            return team_is_allowed_to_bypass_throttle(self.team_id)
        except Exception as e:
            capture_exception(e)
            return True

    def _bucket_keys(self, request: Any) -> list[str]:
        # The project's bucket caps the sum, however many keys or tokens its members make.
        return [self._caller_bucket_key(request), f"transactional_push_send:project:{self.team_id}"]

    def _caller_bucket_key(self, request: Any) -> str:
        auth = request.successful_authenticator
        if isinstance(auth, ProjectSecretAPIKeyAuthentication):
            return f"transactional_push_send:psak:{auth.project_secret_api_key.id}"
        # Only the key that authenticated counts. A workload token is also a bearer value, and it can be minted again.
        personal_key = (
            hashed_personal_api_key_for_throttling(request)
            if getattr(auth, "personal_api_key_hash", None) is not None
            else None
        )
        if personal_key is not None:
            return f"transactional_push_send:key:{personal_key}"
        # A workload token acts as an organization owner, and its sends must not spend that person's limit.
        user_id = None if isinstance(auth, WorkloadAccessTokenAuthentication) else getattr(request.user, "pk", None)
        return (
            f"transactional_push_send:user:{user_id}"
            if user_id is not None
            else f"transactional_push_send:team:{self.team_id}"
        )
