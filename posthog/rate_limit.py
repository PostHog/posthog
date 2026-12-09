import re
import json
import time
import uuid
import hashlib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import timedelta
from functools import lru_cache
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.cache import cache, caches
from django.urls import resolve
from django.utils import timezone
from django.utils.connection import ConnectionProxy

from prometheus_client import Counter
from redis.exceptions import RedisError
from rest_framework import exceptions
from rest_framework.throttling import SimpleRateThrottle, UserRateThrottle
from statshog.defaults.django import statsd

if TYPE_CHECKING:
    # This module is imported by DRF's DEFAULT_THROTTLE_CLASSES setting while rest_framework.views
    # is still initializing, so importing it (or anything that pulls it in) at runtime is circular.
    from rest_framework.request import Request
    from rest_framework.views import APIView

from posthog.auth import (
    OAuthAccessTokenAuthentication,
    PersonalAPIKeyAuthentication,
    ProjectSecretAPIKeyAuthentication,
    SessionAuthentication,
)
from posthog.event_usage import report_user_action
from posthog.exceptions_capture import capture_exception
from posthog.metrics import LABEL_PATH, LABEL_ROUTE, LABEL_TEAM_ID
from posthog.models.instance_setting import get_instance_setting
from posthog.models.team.team import Team
from posthog.models.utils import hash_key_value
from posthog.redis import get_client
from posthog.settings.utils import get_list
from posthog.utils import get_trusted_client_ip, patchable

RATE_LIMIT_EXCEEDED_COUNTER = Counter(
    "rate_limit_exceeded_total",
    "Dropped requests due to rate-limiting, per team_id, scope and route.",
    labelnames=[LABEL_TEAM_ID, "scope", LABEL_PATH, LABEL_ROUTE],
)

RATE_LIMIT_BYPASSED_COUNTER = Counter(
    "rate_limit_bypassed_total",
    "Requests that should be dropped by rate-limiting but allowed by configuration.",
    labelnames=[LABEL_TEAM_ID, LABEL_PATH, LABEL_ROUTE],
)


@lru_cache(maxsize=1)
def get_team_allow_list(_ttl: int) -> list[str]:
    """
    The "allow list" will change way less frequently than it will be called
    _ttl is passed an infrequently changing value to ensure the cache is invalidated after some delay
    """
    return get_list(get_instance_setting("RATE_LIMITING_ALLOW_LIST_TEAMS"))


def team_is_allowed_to_bypass_throttle(team_id: int | None) -> bool:
    """
    Check if a given team_id belongs to a throttle bypass allow list.
    """
    allow_list = get_team_allow_list(round(time.time() / 60))
    return team_id is not None and str(team_id) in allow_list


@lru_cache(maxsize=1)
def is_rate_limit_enabled(_ttl: int) -> bool:
    """
    The setting will change way less frequently than it will be called
    _ttl is passed an infrequently changing value to ensure the cache is invalidated after some delay
    """
    return get_instance_setting("RATE_LIMIT_ENABLED")


path_by_env_pattern = re.compile(r"^/api/environments/(\d+)/")
path_by_team_pattern = re.compile(r"^/api/projects/(\d+)/")
path_by_org_pattern = re.compile(r"^/api/organizations/(.+?)/")  # .+? is non-greedy match, bit faster here


@patchable
def patchable_resolve(path: str):
    return resolve(path)


route_param_pattern = re.compile(r"/(?:\(.*?<(?:\w+:)?(\w+)>.*?\)|<(?:\w+:)?(\w+)>)(?:/|$)")


def replace_with_param_names(route_pattern):
    """
    Replace matched groups in string with their parameter names from the regex pattern.

    Args:
        string: The input string to process
        pattern: The regex pattern with named groups

    Returns:
        String with matched parts replaced by parameter names
    """

    def extract_param_name(m):
        param = m.group(1) or m.group(2)
        if param.startswith("parent_lookup_"):
            param = param[len("parent_lookup_") :]
        if param == "organization_id":
            return "ORG_ID"
        if param == "project_id" or param == "environment_id":
            return "TEAM_ID"
        return param.upper()

    # Convert Django URL parameter syntax to a label-friendly format
    # e.g., "<team_id>" becomes "TEAM_ID
    route_id = route_param_pattern.sub(lambda m: "/" + extract_param_name(m) + "/", route_pattern)
    if route_id.startswith("^"):
        route_id = route_id[1:]
    if route_id.startswith("api/"):
        route_id = "/" + route_id
    if route_id.endswith("$"):
        route_id = route_id[:-1]
    if route_id.endswith("?"):
        route_id = route_id[:-1]
    return route_id


def get_route_from_path(path: str | None) -> str:
    """
    Extract a generic route identifier from a request path to avoid high cardinality
    in metrics. This uses Django's URL resolver to get the actual route pattern
    and normalizes parameter names for use as metric labels.
    """
    if not path:
        return ""

    with suppress(Exception):
        resolved = patchable_resolve(path)
        route_pattern = resolved.route
        if route_pattern:
            return replace_with_param_names(route_pattern)

    route_id = path_by_env_pattern.sub("/api/environments/TEAM_ID/", path)
    route_id = path_by_team_pattern.sub("/api/projects/TEAM_ID/", route_id)
    return path_by_org_pattern.sub("/api/organizations/ORG_ID/", route_id)


def hashed_personal_api_key_for_throttling(request: "Request") -> str | None:
    """
    Return a hash of the personal API key that authenticated this request, or None.

    The authenticator comes first because it holds the key that actually passed validation.
    Scraping the request instead would trust whichever candidate `find_key_with_source` reaches
    first, and that is not always the one that authenticated: the search stops at the header, then
    the body, then the query string, so a request carrying a real key in its body never validates
    the query string. Bucketing on an unvalidated value lets a caller pick its own bucket.

    The scrape stays as a fallback for requests no personal-key authenticator handled. It gets an
    empty body on purpose, because reading `request.data` here consumes the stream and leaves
    `request.body` unreadable for downstream signature verification.
    """
    key_hash = getattr(getattr(request, "successful_authenticator", None), "personal_api_key_hash", None)
    if isinstance(key_hash, str):
        return key_hash

    key_with_source = PersonalAPIKeyAuthentication.find_key_with_source(request, request_data={})
    return hash_key_value(key_with_source[0]) if key_with_source is not None else None


THROTTLE_HISTORY_CACHE_ALIAS = "throttle_history"


class PersonalApiKeyRateThrottle(SimpleRateThrottle):
    DRF_UNITS_PER_REQUEST = 1
    reads_history_from_primary = False
    primary_cache = ConnectionProxy(caches, THROTTLE_HISTORY_CACHE_ALIAS)
    units_to_check: int | None = None
    units_to_charge = 0
    retry_wait = 0.0

    @staticmethod
    def safely_get_team_id_from_view(view):
        """
        Gets the team_id from a view without throwing.

        Not all views have a team_id (e.g. the /organization endpoints),
        and accessing it when it does not exist throws a KeyError. Hence, this method.
        """
        try:
            return getattr(view, "team_id", None)
        except KeyError:
            return None

    @staticmethod
    def safely_get_organization_id_from_view(view):
        """
        Gets the organization_id from a view without throwing.

        `organization_id` on TeamAndOrgViewSetMixin is a @cached_property that can raise
        `NotFound` when the caller has no current organization or the parent route has
        no organization_id kwarg. Hence this method mirrors safely_get_team_id_from_view
        but catches broader exceptions than KeyError.
        """
        try:
            return getattr(view, "organization_id", None)
        except Exception:
            return None

    def load_team_rate_limit(self, team_id):
        # try loading from cache
        rate_limit_cache_key = f"team_ratelimit_{self.scope}_{team_id}"
        cached_rate_limit = self.cache.get(rate_limit_cache_key, None)
        if cached_rate_limit is not None:
            self.rate = cached_rate_limit
        else:
            team = Team.objects.get(id=team_id)
            if not team or not team.api_query_rate_limit:
                return
            self.rate = team.api_query_rate_limit
            self.cache.set(rate_limit_cache_key, self.rate)

        self.num_requests, self.duration = self.parse_rate(self.rate)

    def allow_units(self, request: "Request", view: "APIView", units: int) -> bool:
        self.units_to_check = units
        try:
            return self.allow_request(request, view)
        finally:
            self.units_to_check = None

    def charge_units(self) -> None:
        if not self.units_to_charge:
            return
        try:
            self.primary_cache.set(self.key, [self.now] * self.units_to_charge + self.history, self.duration)
        except Exception as e:
            capture_exception(e)

    def _has_room_for_units(self, request: "Request", view: "APIView", units: int) -> bool:
        self.key = None
        num_requests, duration = self.num_requests, self.duration
        if num_requests is None or duration is None:
            return True
        self.key = self.get_cache_key(request, view)
        if self.key is None:
            return True
        history = self.primary_cache.get(self.key, [])
        self.now = self.timer()
        self.history = [hit for hit in history if hit > self.now - duration]
        self.retry_wait = self._wait_for_room(units + self.DRF_UNITS_PER_REQUEST, num_requests, duration)
        if len(self.history) + units > num_requests:
            return False
        self.units_to_charge = units
        return True

    def _wait_for_room(self, units: int, num_requests: int, duration: int) -> float:
        expiries_needed = len(self.history) + units - num_requests
        if expiries_needed <= 0:
            return 0.0
        if expiries_needed > len(self.history):
            return float(duration)
        return self.history[-expiries_needed] + duration - self.now

    def _would_allow(self, request: "Request", view: "APIView") -> bool:
        if self.units_to_check is not None:
            return self._has_room_for_units(request, view, self.units_to_check)
        if not self.reads_history_from_primary:
            return SimpleRateThrottle.allow_request(self, request, view)
        if not self._has_room_for_units(request, view, self.DRF_UNITS_PER_REQUEST):
            return False
        self.charge_units()
        return True

    def _allow_request_internal(self, request, view, *, personal_api_key_only: bool) -> bool:
        if not is_rate_limit_enabled(round(time.time() / 60)):
            return True

        hashed_personal_api_key = hashed_personal_api_key_for_throttling(request)
        if personal_api_key_only and request.user.is_authenticated and hashed_personal_api_key is None:
            return True

        try:
            team_id = self.safely_get_team_id_from_view(view)
            if team_id is not None and self.scope == HogQLQueryThrottle.scope:
                self.load_team_rate_limit(team_id)

            request_would_be_allowed = self._would_allow(request, view)
            if request_would_be_allowed:
                return True

            path = getattr(request, "path", None)
            route = get_route_from_path(path)

            if team_is_allowed_to_bypass_throttle(team_id):
                statsd.incr(
                    "team_allowed_to_bypass_rate_limit_exceeded",
                    tags={"team_id": team_id, "route": route},
                )
                RATE_LIMIT_BYPASSED_COUNTER.labels(team_id=team_id, path=route, route=route).inc()

                from posthog.clickhouse.query_tagging import tag_queries

                tag_queries(rate_limit_bypass=1)
                return True
            else:
                scope = getattr(self, "scope", None)
                rate = getattr(self, "rate", None)

                statsd.incr(
                    "rate_limit_exceeded",
                    tags={
                        "team_id": team_id,
                        "scope": scope,
                        "rate": rate,
                        "route": route,
                        "hashed_personal_api_key": hashed_personal_api_key,
                    },
                )
                RATE_LIMIT_EXCEEDED_COUNTER.labels(team_id=team_id, scope=scope, path=route, route=route).inc()

            return False
        except Team.DoesNotExist as e:
            capture_exception(e)
            return False
        except Exception as e:
            capture_exception(e)
            return True

    def allow_request(self, request, view):
        # Only rate limit authenticated requests made with a personal API key
        return self._allow_request_internal(request, view, personal_api_key_only=True)

    def get_cache_key(self, request, view):
        """
        Tries the following options in order:
        - personal_api_key
        - team_id
        - user_id
        - ip
        """
        ident = None
        if request.user.is_authenticated:
            ident = hashed_personal_api_key_for_throttling(request)
            if ident is None:
                try:
                    team_id = self.safely_get_team_id_from_view(view)
                    if team_id:
                        ident = team_id
                    else:
                        ident = request.user.pk
                except Exception as e:
                    capture_exception(e)
                    ident = self.get_ident(request)
        else:
            ident = self.get_ident(request)

        return self.cache_format % {"scope": self.scope, "ident": ident}


class UserOrEmailRateThrottle(SimpleRateThrottle):
    """
    Typically throttling is on the user or the IP address.
    For unauthenticated signup/login requests we want to throttle on the email address.
    """

    scope = "user"

    def get_cache_key(self, request, view):
        if request.user and request.user.is_authenticated:
            ident = request.user.pk
        else:
            # For unauthenticated requests, we want to throttle on something unique to the user they are trying to work with
            # This could be email for example when logging in or uuid when verifying email
            ident = request.data.get("email") or request.data.get("uuid") or self.get_ident(request)
            if isinstance(ident, str):
                ident = ident.lower()
            ident = hashlib.sha256(ident.encode()).hexdigest()

        return self.cache_format % {"scope": self.scope, "ident": ident}

    def parse_rate(self, rate):
        """
        Support custom duration formats like "6/20minutes"
        """
        if rate is None:
            return (None, None)

        num, period = rate.split("/")
        num_requests = int(num)

        if period.endswith("minutes"):
            minutes = int(period[:-7])
            duration = minutes * 60
        else:
            # Fall back to default
            num_requests, duration = super().parse_rate(rate)  # type: ignore

        return (num_requests, duration)


class IPThrottle(SimpleRateThrottle):
    """
    Rate limit requests by IP address.
    This is a general purpose throttle that can be used to rate limit any endpoint by IP address.
    You should subclass this and set the rate and scope.
    """

    def get_cache_key(self, request, view):
        from posthog.utils import get_ip_address

        ip = get_ip_address(request)
        return self.cache_format % {"scope": self.scope, "ident": ip}


class SSOLoginThrottle(IPThrottle):
    """Limit SSO login flow starts from one source IP."""

    scope = "sso_login"
    rate = "10/minute"


class SignupIPThrottle(IPThrottle):
    """
    Limit how many accounts one IP address can create.

    Like any DRF throttle, the check reserves a slot when the request arrives, so concurrent requests
    cannot all pass against the same count. The view calls `release` when a request ends without creating
    an account, because a user who retries a form that keeps failing (validation errors, challenges,
    passkey retries) would otherwise lock out their IP for a day. `SignupAttemptIPThrottle` bounds the
    failed attempts instead.

    The reservation and the release both read, change and write the cached history. A per-IP Redis lock
    serializes them, because otherwise one request's write can erase another request's reservation.
    """

    scope = "signup_ip"
    rate = settings.SIGNUP_IP_THROTTLE_RATE
    cache = caches["signup_throttle"]
    reserved = False

    @contextmanager
    def _history_lock(self, key: str) -> Iterator[None]:
        lock = get_client().lock(f"{key}:lock", timeout=5, blocking_timeout=5)
        try:
            acquired = lock.acquire()
        except RedisError as e:
            # Without the lock the throttle still works, with the same race as any DRF throttle.
            capture_exception(e)
            acquired = False
        try:
            yield
        finally:
            if acquired:
                with suppress(RedisError):
                    lock.release()

    def allow_request(self, request: "Request", view: "APIView") -> bool:
        key = self.get_cache_key(request, view) if self.rate is not None else None
        if key is None:
            return super().allow_request(request, view)
        with self._history_lock(key):
            return super().allow_request(request, view)

    def throttle_success(self) -> bool:
        self.reserved = True
        return super().throttle_success()

    def release(self) -> None:
        if not self.reserved or self.key is None:
            return
        self.reserved = False
        try:
            _, duration = self.parse_rate(self.rate)
            with self._history_lock(self.key):
                history = self.cache.get(self.key, [])
                with suppress(ValueError):
                    history.remove(self.now)
                self.cache.set(self.key, history, duration)
        except Exception as e:
            # The request is already failing, so a cache error here must not replace its original error.
            capture_exception(e)


class SignupAttemptIPThrottle(IPThrottle):
    """
    Limit signup requests by IP address, whether they succeed or fail.
    """

    scope = "signup_attempt_ip"
    rate = settings.SIGNUP_ATTEMPT_IP_THROTTLE_RATE


class WebAuthnSignupRegistrationThrottle(IPThrottle):
    """
    Rate limit passkey signup registrations by IP address to avoid a single IP address from initiating too many signups.

    Note: this is effectively 5 attempts per minute, because each attempt issues 2 requests: begin, complete.
    """

    scope = "webauthn_signup_registration_ip"
    rate = "10/minute"


class LeakedKeyReportThrottle(IPThrottle):
    """
    Rate limit the public leaked-key revocation endpoint by IP address.

    This isn't an authorization gate — guessing a valid high-entropy PostHog token
    is computationally infeasible regardless of rate. It just bounds nuisance load
    (hashing + DB lookups against garbage strings) from a single IP.
    """

    scope = "leaked_key_report"
    rate = "10/minute"


class SignupEmailPrecheckThrottle(IPThrottle):
    """
    Rate limit signup email precheck requests by IP.
    """

    scope = "signup_email_precheck"
    rate = "30/minute"


class LoginPrecheckThrottle(IPThrottle):
    """
    Rate limit login precheck requests by IP.

    The response reveals whether an account exists and which sign-in methods it has, so cap it
    per-IP to make bulk enumeration expensive. Per-email throttling would be useless here — enumeration uses a
    different email on every request.
    """

    scope = "login_precheck"
    rate = "30/minute"

    def allow_request(self, request, view):
        # The time-sensitive re-auth modal prechecks the logged-in user's *own* email, and that tells
        # them nothing they don't already have — so exempt exactly that. The endpoint is `AllowAny`
        # with no ownership check, so a broader exemption would let anyone with a throwaway account
        # enumerate other people's sign-in methods for free.
        email = request.data.get("email", "") if isinstance(request.data, dict) else ""
        if request.user.is_authenticated and email and email.casefold() == (request.user.email or "").casefold():
            return True
        return super().allow_request(request, view)


class SignupResendInviteThrottle(UserOrEmailRateThrottle):
    """
    Rate limit signup invite-resend requests per email address.

    Resending an invite triggers a real email side effect, so the per-email cap
    bounds inbox spam to a victim regardless of how many IPs an attacker rotates
    through.
    """

    scope = "signup_resend_invite"
    rate = "5/hour"


# Requesting PostHog AI access emails the org admins, so cap it per user and per IP
# to keep a single member (or a shared-IP burst) from spamming admins' inboxes.
class PostHogAIAccessRequestUserThrottle(UserRateThrottle):
    scope = "posthog_ai_access_request_user"
    rate = "1/day"


class PostHogAIAccessRequestIPThrottle(IPThrottle):
    scope = "posthog_ai_access_request_ip"
    rate = "1/day"


# Each estimate compiles HogQL and runs a Trino EXPLAIN. Unlike the default throttles, this one also counts browser sessions.
class ManagedWarehouseEstimateThrottle(UserRateThrottle):
    scope = "managed_warehouse_estimate"
    rate = "30/minute"


class CodexConnectUserThrottle(UserRateThrottle):
    scope = "codex_connect_user"
    rate = "10/hour"


class _WorkloadTrustPolicyRequestThrottle(SimpleRateThrottle):
    """One bucket per user and project, because each request asks the organization's admins to act."""

    def get_cache_key(self, request: "Request", view: "APIView") -> str | None:
        if not request.user.is_authenticated:
            return None
        team_id = PersonalApiKeyRateThrottle.safely_get_team_id_from_view(view)
        return self.cache_format % {"scope": self.scope, "ident": f"{team_id}:{request.user.pk}"}


class WorkloadTrustPolicyRequestBurstThrottle(_WorkloadTrustPolicyRequestThrottle):
    scope = "workload_trust_policy_request_burst"
    rate = "10/hour"


class WorkloadTrustPolicyRequestSustainedThrottle(_WorkloadTrustPolicyRequestThrottle):
    scope = "workload_trust_policy_request_sustained"
    rate = "30/day"


# Each lookup calls the workload provider's API, often on a budget shared with the team's integration.
class WorkloadSubjectLookupThrottle(UserRateThrottle):
    scope = "workload_subject_lookup"
    rate = "30/minute"


class _OrganizationPersonalAPIKeyBulkActionThrottle(SimpleRateThrottle):
    """One bucket per organization, shared by the roll all and revoke all actions.

    Each bulk action writes every key that reaches the organization and emails each key owner. The bucket is per
    organization, so a second admin gets no new budget. This is a plain `SimpleRateThrottle`, so it applies to session
    requests and does not depend on the RATE_LIMIT_ENABLED instance setting.

    The rates allow the incident path: a run, retries after a partial failure, and a revoke after a roll. The actions
    on one key do not use this bucket, so an admin can still roll or revoke a single key when the bucket is empty.
    """

    def get_cache_key(self, request: "Request", view: "APIView") -> str:
        organization_id = PersonalApiKeyRateThrottle.safely_get_organization_id_from_view(view)
        ident = organization_id or (request.user.pk if request.user.is_authenticated else self.get_ident(request))
        return self.cache_format % {"scope": self.scope, "ident": ident}


class OrganizationPersonalAPIKeyBulkActionBurstThrottle(_OrganizationPersonalAPIKeyBulkActionThrottle):
    scope = "organization_personal_api_key_bulk_action_burst"
    rate = "3/minute"


class OrganizationPersonalAPIKeyBulkActionSustainedThrottle(_OrganizationPersonalAPIKeyBulkActionThrottle):
    scope = "organization_personal_api_key_bulk_action_sustained"
    rate = "10/hour"


class BurstRateThrottle(PersonalApiKeyRateThrottle):
    # Throttle class that's applied on all endpoints (except for capture + decide)
    # Intended to block quick bursts of requests, per project
    scope = "burst"
    rate = "480/minute"


class SustainedRateThrottle(PersonalApiKeyRateThrottle):
    # Throttle class that's applied on all endpoints (except for capture + decide)
    # Intended to block slower but sustained bursts of requests, per project
    scope = "sustained"
    rate = "4800/hour"


class PersonalApiKeyOrUserRateThrottle(PersonalApiKeyRateThrottle):
    """
    Rate limit both personal API key and web-authenticated user requests.
    """

    def allow_request(self, request, view):
        return self._allow_request_internal(request, view, personal_api_key_only=False)


class PersonalOrProjectSecretApiKeyRateThrottle(PersonalApiKeyRateThrottle):
    """
    Rate limit personal API key and project secret API key (PSAK) requests, keyed per key.

    PSAK requests carry no personal API key, so they slip past PersonalApiKeyRateThrottle's
    personal_api_key_only gate; this also throttles them. Session/web users still bypass.
    """

    def allow_request(self, request, view):
        if isinstance(request.successful_authenticator, ProjectSecretAPIKeyAuthentication):
            return self._allow_request_internal(request, view, personal_api_key_only=False)
        return super().allow_request(request, view)

    def get_cache_key(self, request, view):
        auth = request.successful_authenticator
        if isinstance(auth, ProjectSecretAPIKeyAuthentication):
            return self.cache_format % {"scope": self.scope, "ident": f"psak:{auth.project_secret_api_key.id}"}
        return super().get_cache_key(request, view)


class ProjectSecretApiKeyTeamRateThrottle(PersonalApiKeyRateThrottle):
    """
    Per-team aggregate throttle for project secret API key (PSAK) requests.

    Stack alongside a per-key throttle (PersonalOrProjectSecretApiKeyRateThrottle) so a project's
    total PSAK load is capped regardless of how many keys it mints — the per-key throttle gives
    each credential a fair budget, this caps the sum. Only PSAK requests count; any other auth
    (personal key, OAuth, session) bypasses and is left to its own throttles.
    """

    def allow_request(self, request, view):
        if isinstance(request.successful_authenticator, ProjectSecretAPIKeyAuthentication):
            return self._allow_request_internal(request, view, personal_api_key_only=False)
        return True

    def get_cache_key(self, request, view):
        team_id = request.successful_authenticator.project_secret_api_key.team_id
        return self.cache_format % {"scope": self.scope, "ident": f"psak-team:{team_id}"}


def reserve_units(
    throttles: Sequence[PersonalOrProjectSecretApiKeyRateThrottle | ProjectSecretApiKeyTeamRateThrottle],
    request: "Request",
    view: "APIView",
    units: int,
) -> None:
    if units < 1:
        return
    admitted = [throttle.allow_units(request, view, units) for throttle in throttles]
    if not all(admitted):
        raise exceptions.Throttled(wait=max(throttle.retry_wait for throttle in throttles))
    for throttle in throttles:
        throttle.charge_units()


class ClickHouseBurstRateThrottle(PersonalApiKeyRateThrottle):
    # Throttle class that's a bit more aggressive and is used specifically on endpoints that hit ClickHouse
    # Intended to block quick bursts of requests, per project
    scope = "clickhouse_burst"
    rate = "240/minute"


class ClickHouseSustainedRateThrottle(PersonalApiKeyRateThrottle):
    # Throttle class that's a bit more aggressive and is used specifically on endpoints that hit ClickHouse
    # Intended to block slower but sustained bursts of requests, per project
    scope = "clickhouse_sustained"
    rate = "1200/hour"


class _BillingReadRateThrottle(PersonalApiKeyOrUserRateThrottle):
    """Holds two budgets: one for token callers and one for the app's browser sessions.

    Token callers are personal keys, OAuth tokens, the MCP and project secret keys. They spend
    `scope` at `rate`. A browser session spends `session_scope` at `session_rate`. The two scopes
    are separate, so a person's reads in the app do not use up the budget of their agent, and the
    reverse. Each budget keys a request by personal key, else by project on a project route, else
    by user.
    """

    session_scope: str
    session_rate: str

    def allow_request(self, request, view):
        if isinstance(getattr(request, "successful_authenticator", None), SessionAuthentication):
            # DRF makes a new throttle object for each request, so these assignments change the
            # budget of this request only.
            self.scope = self.session_scope
            self.rate = self.session_rate
            self.num_requests, self.duration = self.parse_rate(self.rate)
        return super().allow_request(request, view)


class BillingReadBurstRateThrottle(_BillingReadRateThrottle):
    """Burst limit on the organization and project billing reads. Its own scopes, so a client that
    hammers billing does not spend the caller's general budget, and the reverse. The token rate
    starts low and loosens with production evidence.

    The session rate sits above what the app's pages can send. One filter change on the usage or
    spend page sends one read, after the 200 ms debounce in `billingUsageLogic` and
    `billingSpendLogic`. So filter changes send at most 300 reads a minute from one page.
    """

    scope = "billing_read_burst"
    rate = "30/minute"
    session_scope = "billing_read_session_burst"
    session_rate = "480/minute"


class BillingReadSustainedRateThrottle(_BillingReadRateThrottle):
    # To reach the session rate, a person changes a filter more than once a second for a full hour.
    scope = "billing_read_sustained"
    rate = "300/hour"
    session_scope = "billing_read_session_sustained"
    session_rate = "4800/hour"


# copy_flags fans out to up to 50 target projects per call, creating a feature flag (and any
# missing cohorts) in each one, a much heavier write than most endpoints, so it gets its own
# tighter budget instead of the general per-project Burst/SustainedRateThrottle. It's a plain
# Postgres write path (no ClickHouse), so it doesn't need the ClickHouse*RateThrottle pair.
# PersonalApiKeyOrUserRateThrottle applies regardless of auth method, covering the
# session-authenticated bulk-copy UI too. That UI (frontend/src/scenes/feature-flags/
# flagSelectionLogic.ts) awaits one copy_flags call per flag, sequentially, for up to 100 flags
# in one operation, and does not retry on 429, so the burst rate has to clear a full legitimate
# session (which can complete in well under a minute when each call is fast) without tripping.
class CopyFlagsBurstRateThrottle(PersonalApiKeyOrUserRateThrottle):
    # 120/minute clears a full 100-call session with headroom even if every call returns quickly,
    # while still catching a tight scripted loop well beyond normal bulk-copy usage.
    scope = "copy_flags_burst"
    rate = "120/minute"


class CopyFlagsSustainedRateThrottle(PersonalApiKeyOrUserRateThrottle):
    # Bounds an hour to a couple of full bulk-copy sessions plus retries, well short of what
    # sustained abuse could rack up unthrottled.
    scope = "copy_flags_sustained"
    rate = "300/hour"


# One delete_in_projects call deletes a flag in up to 50 projects, so it gets its own budget.
class DeleteFlagInProjectsBurstRateThrottle(PersonalApiKeyOrUserRateThrottle):
    scope = "delete_flag_in_projects_burst"
    rate = "60/minute"


class DeleteFlagInProjectsSustainedRateThrottle(PersonalApiKeyOrUserRateThrottle):
    scope = "delete_flag_in_projects_sustained"
    rate = "300/hour"


class _TeamBucketRateThrottle(PersonalApiKeyOrUserRateThrottle):
    """One bucket per project regardless of auth method, for endpoints whose cost has to be capped
    project-wide rather than per credential.

    The parent idents personal-API-key requests by key hash, so each key a user mints would
    otherwise get its own full budget of whatever the endpoint spends. Same reasoning as
    ProjectSecretApiKeyTeamRateThrottle's team-wide bucket.
    """

    def get_cache_key(self, request: "Request", view: "APIView") -> str:
        team_id = self.safely_get_team_id_from_view(view)
        if team_id is not None:
            ident = team_id
        elif request.user.is_authenticated:
            ident = request.user.pk
        else:
            ident = self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class _UserBucketRateThrottle(PersonalApiKeyOrUserRateThrottle):
    """One bucket per credential (personal API key hash, unless `bucket_per_api_key` is off, else user) even on team-scoped views, for
    endpoints where one user must not be able to drain the whole team's budget.

    The parent's cache key idents a session-authenticated request on a team view by team id, which
    would collapse every member of the team into one bucket.
    """

    # Off where rolling a personal API key must not start a fresh budget.
    bucket_per_api_key = True

    def get_cache_key(self, request: "Request", view: "APIView") -> str:
        if request.user.is_authenticated:
            ident = (self.bucket_per_api_key and hashed_personal_api_key_for_throttling(request)) or request.user.pk
        else:
            ident = self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


def exhausted_throttle_wait(throttle: PersonalApiKeyRateThrottle, request: "Request", view: "APIView") -> float | None:
    if throttle.num_requests is None or throttle.duration is None:
        return None
    throttle.key = throttle.get_cache_key(request, view)
    throttle.now = throttle.timer()
    try:
        cached_history = throttle.cache.get(throttle.key, [])
    except Exception as e:
        capture_exception(e)
        return None
    throttle.history = [hit for hit in cached_history if hit > throttle.now - throttle.duration]
    if len(throttle.history) < throttle.num_requests:
        return None
    return throttle.wait()


# The heatmap page pre-flight makes one outbound fetch of a caller-supplied page per uncached probe,
# holding a web worker for as long as that page takes to answer, so its budget is about worker
# occupancy rather than about protecting our own datastores. A legitimate caller needs one probe per
# heatmap view or per capture-method switch in the wizard, and settled verdicts are cached, so these
# rates clear a team's worth of concurrent viewers while capping a scripted loop of cold probes.
class HeatmapPreflightBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "heatmap_preflight_burst"
    rate = "30/minute"


class HeatmapPreflightSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "heatmap_preflight_sustained"
    rate = "300/hour"


class DataQualityRunBurstRateThrottle(_UserBucketRateThrottle):
    scope = "data_quality_run_burst"
    rate = "20/minute"


class DataQualityRunSustainedRateThrottle(_UserBucketRateThrottle):
    scope = "data_quality_run_sustained"
    rate = "60/hour"


class DataQualityRunProjectRateThrottle(_TeamBucketRateThrottle):
    scope = "data_quality_run_project"
    rate = "180/hour"


# Planning or applying a model rename builds the team's catalog and resolves every model that reads the renamed
# one, inside a web request. The project-global Burst/Sustained pair throttles only personal API keys, so these
# also cover the session-authenticated UI. The plan and the rename share each bucket.
class ModelRenameBurstRateThrottle(_UserBucketRateThrottle):
    scope = "model_rename_burst"
    rate = "10/minute"


class ModelRenameSustainedRateThrottle(_UserBucketRateThrottle):
    scope = "model_rename_sustained"
    rate = "60/hour"


class ResumeSchedulesBurstRateThrottle(_UserBucketRateThrottle):
    scope = "resume_schedules_burst"
    bucket_per_api_key = False
    rate = "5/minute"


class ResumeSchedulesSustainedRateThrottle(_UserBucketRateThrottle):
    scope = "resume_schedules_sustained"
    bucket_per_api_key = False
    rate = "30/hour"


class ResumeBurstRateThrottle(_UserBucketRateThrottle):
    scope = "resume_burst"
    bucket_per_api_key = False
    rate = "20/minute"


class ResumeSustainedRateThrottle(_UserBucketRateThrottle):
    scope = "resume_sustained"
    bucket_per_api_key = False
    rate = "120/hour"


# The llms.txt fetch pulls a caller-supplied file of up to 1 MB from an arbitrary host, holding a web
# worker for the whole transfer, so like the heatmap pre-flight its budget is about worker occupancy.
# It is not covered by the project-global Burst/Sustained pair, which only ever throttles personal
# API key traffic and lets the session-authenticated UI through untouched. A legitimate caller needs
# one fetch per coverage analysis, so these rates clear a team's worth of concurrent viewers while
# capping a scripted loop.
class LlmsTxtFetchBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "llms_txt_fetch_burst"
    rate = "20/minute"


class LlmsTxtFetchSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "llms_txt_fetch_sustained"
    rate = "200/hour"


# A metric catalog search can embed its query through the shared embedding worker, which spends model
# provider budget on every call. The project-global pair skips session-authenticated requests, so this
# team bucket caps browser and agent callers alike. An agent makes a few searches per question.
class MetricSearchBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "metric_search_burst"
    rate = "60/minute"


class MetricSearchSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "metric_search_sustained"
    rate = "1200/hour"


# Each read of the suggested metrics list builds the reader's table access for every environment of the project. The
# project-global pair skips session-authenticated requests, so this per-person bucket caps browser callers too.
class MetricSuggestionListBurstRateThrottle(_UserBucketRateThrottle):
    scope = "metric_suggestion_list_burst"
    rate = "30/minute"
    bucket_per_api_key = False


class MetricSuggestionListSustainedRateThrottle(_UserBucketRateThrottle):
    scope = "metric_suggestion_list_sustained"
    rate = "300/hour"
    bucket_per_api_key = False


class MetricSuggestionRefreshRateThrottle(_UserBucketRateThrottle):
    scope = "metric_suggestion_refresh"
    rate = "20/hour"
    bucket_per_api_key = False


# A metric write that changes its name, description or unit schedules an embedding call, so writes get
# the same kind of team bucket. Setting up a catalog creates a few dozen metrics at a time.
class MetricWriteBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "metric_write_burst"
    rate = "60/minute"


class MetricWriteSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "metric_write_sustained"
    rate = "600/hour"


# Site discovery can fetch several small public resources per request and holds the web worker for
# the complete chain. The project-wide API throttles do not cover session-authenticated requests,
# so this separate team bucket also limits browser callers.
class ContentAutopilotDiscoveryBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "content_autopilot_discovery_burst"
    rate = "10/minute"


class ContentAutopilotDiscoverySustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "content_autopilot_discovery_sustained"
    rate = "100/hour"


# Each AEO prompt suggestion request queues a Celery job with up to four model calls and several web
# searches, so it costs model credits. This team bucket also covers browser callers.
class AEOPromptSuggestionsBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_prompt_suggestions_burst"
    rate = "5/minute"


class AEOPromptSuggestionsSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_prompt_suggestions_sustained"
    rate = "30/hour"


# AEO keyword suggestions queue the same kind of Celery job, so they get the same limits in a bucket of their own.
class AEOKeywordSuggestionsBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_keyword_suggestions_burst"
    rate = "5/minute"


class AEOKeywordSuggestionsSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_keyword_suggestions_sustained"
    rate = "30/hour"


# AEO setup runs a prompt and a keyword suggestion call in one job, so it gets tighter limits of its own.
class AEOSetupBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_setup_burst"
    rate = "3/minute"


class AEOSetupSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_setup_sustained"
    rate = "10/hour"


# The AEO keyword report and modifiers recompute their numbers from every answered check in the window
# on each request, matching each keyword against each answer text in Postgres or scanning every search in
# Python. The project-global Burst/Sustained pair never throttles the session-authenticated UI, so this
# team bucket bounds how often a browser or a script can start that work. The two endpoints share it.
class AEOTopicRelabelBurstRateThrottle(_TeamBucketRateThrottle):
    """A topic rename, merge or removal rewrites the label on every past check of the topic, so the project's
    rewrites are capped, whoever sends them."""

    scope = "aeo_topic_relabel_burst"
    rate = "10/minute"


class AEOTopicRelabelSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_topic_relabel_sustained"
    rate = "60/hour"


class AEOKeywordReportBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_keyword_report_burst"
    rate = "30/minute"


class AEOKeywordReportSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_keyword_report_sustained"
    rate = "300/hour"


# An AEO search detail runs one aggregation over the window's searches per distinct search, and each
# distinct search is a new cache entry. Expanding rows is a click per request, so the rates clear a
# person reading the overview while bounding a loop of searches that start cold reads.
class AEOSearchDetailBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_search_detail_burst"
    rate = "60/minute"


class AEOSearchDetailSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_search_detail_sustained"
    rate = "600/hour"


# An AEO brand detail aggregates two windows of checks, citations and searches per brand and filter set, and each
# new set starts a cold read. A person switches brands and filters a click at a time, so the rates clear a reader
# while bounding a loop that varies the filters.
class AEOBrandDetailBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_brand_detail_burst"
    rate = "60/minute"


class AEOBrandDetailSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_brand_detail_sustained"
    rate = "600/hour"


# The AEO last run time is read when the report opens and again each time its numbers reload, so a person reads it
# about once per filter click. The rates clear a reader while bounding a loop of session requests, which the
# project-global Burst/Sustained pair does not count.
class AEOLastRunBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_last_run_burst"
    rate = "60/minute"


class AEOLastRunSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_last_run_sustained"
    rate = "600/hour"


# AEO rankings aggregate the window's checks and brand rows, its topic matrix included, and each distinct set of
# filters is a new cache entry. A filter change on the Rankings tab is one request, so it gets the search detail's
# rates in a bucket of its own.
class AEORankingsBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_rankings_burst"
    rate = "60/minute"


class AEORankingsSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_rankings_sustained"
    rate = "600/hour"


# AEO movers aggregate the prompts and pages of the window and of the window before it, and each distinct window
# is a new read. A filter change on the Overview tab is one request, so it gets the rankings' rates.
class AEOMoversBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_movers_burst"
    rate = "60/minute"


class AEOMoversSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_movers_sustained"
    rate = "600/hour"


# An AEO topic brand drill-down aggregates the window's checks and brand rows of one topic, and each distinct
# topic and brand is a new cache entry. Opening a matrix cell is a click per request, so it gets the search
# detail's rates in a bucket of its own.
class AEOTopicBrandPromptsBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_topic_brand_prompts_burst"
    rate = "60/minute"


class AEOTopicBrandPromptsSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_topic_brand_prompts_sustained"
    rate = "600/hour"


# An AEO head-to-head drill-down aggregates the window's checks and brand rows of one topic, and each distinct
# topic and competitor is a new cache entry. Opening a topic is a click per request, so it gets the topic brand
# drill-down's rates in a bucket of its own.
class AEOHeadToHeadPromptsBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_head_to_head_prompts_burst"
    rate = "60/minute"


class AEOHeadToHeadPromptsSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "aeo_head_to_head_prompts_sustained"
    rate = "600/hour"


# The batch session-context endpoint computes experiment context for up to 20 recordings per
# call, in up to several per-day ClickHouse scan sets — heavier than most ClickHouse endpoints
# — and its primary caller is the session-authenticated replay/experiment UI, which the
# ClickHouse*RateThrottle pair deliberately does not cover. PersonalApiKeyOrUserRateThrottle
# applies regardless of auth method. The UI fires at most one prefetch per user action (page
# load, filter change — debounced client-side — or recording open), and repeats hit the
# server-side cache, so these rates clear a whole project's worth of concurrent viewers while
# capping a scripted loop of cold batches.
class SessionContextsBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "session_contexts_burst"
    rate = "60/minute"


class SessionContextsSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "session_contexts_sustained"
    rate = "600/hour"


# Feature flag request usage scans up to 31 days of billing events in ClickHouse. Its primary
# caller is the session-authenticated feature flags UI, which the generic ClickHouse throttle
# pair does not cover. Use a team-wide bucket so users and API keys share one query budget.
class FeatureFlagRequestUsageBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "feature_flag_request_usage_burst"
    rate = "30/minute"


class FeatureFlagRequestUsageSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "feature_flag_request_usage_sustained"
    rate = "300/hour"


# Fingerprint projection runs t-SNE synchronously over up to 250 high-dimensional embeddings.
# Query endpoint defaults only cover personal API keys, so use a team-wide bucket to include
# session callers and prevent forced refreshes from consuming application workers without bound.
class ErrorTrackingFingerprintProjectionBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "error_tracking_fingerprint_projection_burst"
    rate = "10/minute"


class ErrorTrackingFingerprintProjectionSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "error_tracking_fingerprint_projection_sustained"
    rate = "100/hour"


# The source maps examples scan reads the properties of every exception in the last 24 hours, and
# browser sessions skip the default throttles. A team-wide bucket caps the project's total scans.
# Each open of the examples dialog runs one scan, so these rates leave room for normal use.
class ErrorTrackingSourceMapsExamplesBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "error_tracking_source_maps_examples_burst"
    rate = "10/minute"


class ErrorTrackingSourceMapsExamplesSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "error_tracking_source_maps_examples_sustained"
    rate = "100/hour"


# The logs anomaly scan aggregates weeks of baseline slices from ClickHouse in one synchronous
# request — the heaviest single query the logs product exposes, budgeted at gigabytes of reads
# per call. A team-wide bucket caps the project's total spend regardless of how many users or
# keys fire scans; repeats within a minute are served from the endpoint's short-TTL cache, so
# a legitimate UI or agent session needs only a handful of cold scans per hour.
class LogsAnomalyScanBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "logs_anomaly_scan_burst"
    rate = "6/minute"


class LogsAnomalyScanSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "logs_anomaly_scan_sustained"
    rate = "60/hour"


# Series band charts read a 6-week window of the logs_volume_buckets rollup — a few orders of
# magnitude cheaper than the anomaly scan above, but still a browse surface that fires on every
# service pick, so a team bucket keeps a click-happy session from stacking ClickHouse reads.
class LogsSeriesBandsBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "logs_series_bands_burst"
    rate = "30/minute"


class LogsSeriesBandsSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "logs_series_bands_sustained"
    rate = "600/hour"


# The experiment session-bucket endpoint scans every session in an experiment's recent run
# window rather than a known id list, so one call is heavier than a session-context batch. Same
# project-wide bucketing and same session-authenticated caller as those, at a lower rate: the UI
# fires at most one per filter change (debounced), and repeats hit the server-side cache.
class SessionBucketsBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "session_buckets_burst"
    rate = "20/minute"


class SessionBucketsSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "session_buckets_sustained"
    rate = "200/hour"


# The experiment session-event-delta endpoint compares every event name in an experiment's recent
# window, so unlike the bucket scan beside it there is no event-name predicate for ClickHouse to
# prune on and one call is the heaviest in this family. Same project-wide bucketing and same
# session-authenticated caller, at a lower rate again: the panel is opened deliberately rather than
# loaded with the tab, and repeats hit a 15-minute server-side cache.
class SessionEventDeltasBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "session_event_deltas_burst"
    rate = "10/minute"


class SessionEventDeltasSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "session_event_deltas_sustained"
    rate = "100/hour"


# The scanner volume estimate can run two ClickHouse queries per call, and its primary caller is
# the session-authenticated editor, which the ClickHouse*RateThrottle pair does not cover.
class ReplayVisionEstimateBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "replay_vision_estimate_burst"
    rate = "20/minute"


class ReplayVisionEstimateSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "replay_vision_estimate_sustained"
    rate = "200/hour"


# The highlight feed windows, ranks and hydrates a slice of the team's observation history per call, and
# its primary caller is the session-authenticated home tab, which the default Burst/Sustained
# throttles bypass. Team-wide bucket so minting keys doesn't multiply the budget.
class ReplayVisionHighlightFeedBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "replay_vision_highlight_feed_burst"
    rate = "60/minute"


class ReplayVisionHighlightFeedSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "replay_vision_highlight_feed_sustained"
    rate = "600/hour"


# Theme and group summaries aggregate a window of observation history per call, and scouts call them on a
# schedule, so they get their own team bucket and never use up the highlight feed's.
class ReplayVisionClustersBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "replay_vision_clusters_burst"
    rate = "60/minute"


class ReplayVisionClustersSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "replay_vision_clusters_sustained"
    rate = "600/hour"


# Impression reports arrive while a reader scrolls, so they get their own per-user bucket and never use up the
# team's feed bucket.
class ReplayVisionHighlightFeedImpressionsRateThrottle(_UserBucketRateThrottle):
    scope = "replay_vision_highlight_feed_impressions"
    rate = "120/minute"


# Each observation search makes a synchronous embedding request and a brute-force cosine scan over
# the team's embedding rows, and its primary caller is the session-authenticated Search tab, which
# the default Burst/Sustained throttles bypass. The burst bucket is per credential so one user
# iterating on queries can't lock the Search tab for the rest of the team; the sustained bucket is
# per team so the total spend stays capped regardless of how many users or keys share it.
class ReplayVisionSearchBurstRateThrottle(_UserBucketRateThrottle):
    scope = "replay_vision_search_burst"
    rate = "30/minute"


class ReplayVisionSearchSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "replay_vision_search_sustained"
    rate = "300/hour"


# Creating an export renders it, and an API-created export holds a web worker while the render
# runs. The default Burst/Sustained throttles bucket per personal API key and skip session traffic,
# so a script with several keys, or a burst from the UI, is not capped per project. A person
# exports one asset per click, so these rates leave room for normal use and scripts while capping
# a bulk script that starts hundreds of exports at once.
class ExportCreateBurstRateThrottle(_TeamBucketRateThrottle):
    scope = "export_create_burst"
    rate = "60/minute"


class ExportCreateSustainedRateThrottle(_TeamBucketRateThrottle):
    scope = "export_create_sustained"
    rate = "600/hour"


class _AIThrottleBase(UserRateThrottle):
    action_name: str

    def allow_request(self, request, view):
        request_allowed = super().allow_request(request, view)
        if not request_allowed and request.user.is_authenticated:
            report_user_action(request.user, self.action_name, request=request)
        return request_allowed


class AIBurstRateThrottle(_AIThrottleBase):
    scope = "ai_burst"
    rate = "10/minute"
    action_name = "ai burst rate limited"


class AISustainedRateThrottle(_AIThrottleBase):
    scope = "ai_sustained"
    rate = "100/day"
    action_name = "ai sustained rate limited"


class AIResearchBurstRateThrottle(_AIThrottleBase):
    scope = "ai_research_burst"
    rate = "3/minute"
    action_name = "ai research burst rate limited"


class AIResearchSustainedRateThrottle(_AIThrottleBase):
    scope = "ai_research_sustained"
    rate = "10/day"
    action_name = "ai research sustained rate limited"


def is_team_exempt_from_ai_rate_limit(team_id: int) -> bool:
    """Check if a team is exempt from AI rate limits via the posthog-ai-rate-limit-exemptions feature flag."""
    import posthoganalytics

    from posthog.utils import get_instance_region

    region = get_instance_region()
    if not region:
        return False

    raw_payload = posthoganalytics.get_feature_flag_payload("posthog-ai-rate-limit-exemptions", "internal_rate_limits")
    if raw_payload is None:
        return False

    try:
        payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
    except (json.JSONDecodeError, TypeError):
        return False

    if not isinstance(payload, dict):
        return False

    exempt_team_ids = payload.get(region, [])
    return team_id in exempt_team_ids


class LLMProxyBurstRateThrottle(UserRateThrottle):
    scope = "llm_proxy_burst"
    rate = "2/minute"


class LLMProxySustainedRateThrottle(UserRateThrottle):
    scope = "llm_proxy_sustained"
    rate = "10/hour"


class LLMProxyDailyRateThrottle(UserRateThrottle):
    scope = "llm_proxy_daily"
    rate = "20/day"


class LLMProxyBYOKBurstRateThrottle(UserRateThrottle):
    scope = "llm_proxy_byok_burst"
    rate = "30/minute"


class LLMProxyBYOKSustainedRateThrottle(UserRateThrottle):
    scope = "llm_proxy_byok_sustained"
    rate = "500/hour"


class LLMProxyBYOKDailyRateThrottle(UserRateThrottle):
    scope = "llm_proxy_byok_daily"
    rate = "2000/day"


class HogQLQueryThrottle(PersonalApiKeyRateThrottle):
    # Lower rate limit for HogQL queries
    scope = "query"
    rate = "120/hour"


class APIQueriesBurstThrottle(PersonalApiKeyRateThrottle):
    scope = "api_queries_burst"
    rate = "240/minute"


class APIQueriesSustainedThrottle(PersonalApiKeyRateThrottle):
    scope = "api_queries_sustained"
    rate = "2400/hour"


class AIObservabilityTextReprBurstThrottle(PersonalApiKeyRateThrottle):
    scope = "llm_analytics_text_repr_burst"
    rate = "120/minute"


class AIObservabilityTextReprSustainedThrottle(PersonalApiKeyRateThrottle):
    scope = "llm_analytics_text_repr_sustained"
    rate = "600/hour"


class _TranslationMemberRateThrottle(_UserBucketRateThrottle):
    """One bucket per member, so one member translating a lot cannot lock the rest of the team out. A team-wide
    bucket would also count the requests these refuse, so one member could still drain it in seconds."""

    bucket_per_api_key = False


class AIObservabilityTranslationBurstThrottle(_TranslationMemberRateThrottle):
    scope = "llm_analytics_translation_burst"
    rate = "30/minute"


class AIObservabilityTranslationSustainedThrottle(_TranslationMemberRateThrottle):
    scope = "llm_analytics_translation_sustained"
    rate = "200/hour"


class AIObservabilityTranslationDailyThrottle(_TranslationMemberRateThrottle):
    scope = "llm_analytics_translation_daily"
    rate = "500/day"


class AIBlobBurstThrottle(_UserBucketRateThrottle):
    # A trace page requests one blob per media item, so the budget is generous but also covers session users.
    scope = "ai_blob_burst"
    rate = "600/minute"


class AIBlobSustainedThrottle(_UserBucketRateThrottle):
    scope = "ai_blob_sustained"
    rate = "20000/hour"


class AIObservabilitySummarizationBurstThrottle(PersonalApiKeyOrUserRateThrottle):
    # Rate limit for LLM-powered summarization endpoint
    # Conservative limits to control OpenAI API costs
    scope = "llm_analytics_summarization_burst"
    rate = "50/minute"


class AIObservabilitySummarizationSustainedThrottle(PersonalApiKeyOrUserRateThrottle):
    # Rate limit for LLM-powered summarization endpoint
    # Conservative limits to control OpenAI API costs
    scope = "llm_analytics_summarization_sustained"
    rate = "200/hour"


class AIObservabilitySummarizationDailyThrottle(PersonalApiKeyOrUserRateThrottle):
    # Daily cap for LLM-powered summarization endpoint
    # Hard limit to prevent runaway costs
    scope = "llm_analytics_summarization_daily"
    rate = "500/day"


class AIObservabilityBackfillEstimateThrottle(_UserBucketRateThrottle):
    """`estimate` runs a synchronous ClickHouse count, so a caller could otherwise saturate the
    query pool by resubmitting wide windows. Its own bucket keeps the call the UI makes on every
    window change from using up the caller's budget for starting a backfill.

    Per credential so one user changing the window cannot lock the tab for the rest of the team.
    The aggregate is capped by the team-wide companion below."""

    scope = "llma_eval_backfill_estimate"
    rate = "20/minute"


class AIObservabilityBackfillCreateThrottle(_UserBucketRateThrottle):
    """`create` runs the same ClickHouse count as `estimate`, and also starts a workflow."""

    scope = "llma_eval_backfill_create"
    rate = "10/minute"


# The buckets above ident a personal-API-key request by key hash, so every key a user mints gets a
# full budget of the counts these two actions run, and each member of the team gets one as well.
# The query pool they spend is shared PostHog infrastructure, so the total needs a bucket of its own,
# the same pairing ReplayVisionSearch uses. An hour at ten times the per-minute burst leaves a team's
# worth of concurrent editors untouched while capping a scripted loop across credentials.
class AIObservabilityBackfillEstimateSustainedThrottle(_TeamBucketRateThrottle):
    scope = "llma_eval_backfill_estimate_sustained"
    rate = "200/hour"


class AIObservabilityBackfillCreateSustainedThrottle(_TeamBucketRateThrottle):
    scope = "llma_eval_backfill_create_sustained"
    rate = "100/hour"


# Each `test_on_sample` call runs up to three judge calls on the team's own provider key, so a loop
# spends the customer's model quota and holds a web worker per call. Per credential, so one user
# testing a prompt cannot lock the rest of the team out, with a team bucket capping the total.
# Both windows are a minute, so someone who hits a limit waits seconds, not an hour.
class AIObservabilityEvaluationJudgeTestThrottle(_UserBucketRateThrottle):
    scope = "llma_eval_judge_test"
    rate = "10/minute"


class AIObservabilityEvaluationJudgeTestTeamThrottle(_TeamBucketRateThrottle):
    scope = "llma_eval_judge_test_team"
    rate = "30/minute"


class _CustomSourceAIBuilderThrottle(PersonalApiKeyOrUserRateThrottle):
    """Per-team throttle for the (paid, Opus-backed) custom-source AI manifest builder.

    One drafting request fans out to several Opus calls and isn't billed to the customer, so the
    budget is keyed per team rather than per user: the whole org shares one bucket regardless of
    auth type, which caps cost and stops the endpoint being used as a free Opus proxy. Session/web
    users are the primary callers, so they're throttled too (not just personal API keys).
    """

    def get_cache_key(self, request, view):
        team_id = self.safely_get_team_id_from_view(view)
        if team_id is not None:
            return self.cache_format % {"scope": self.scope, "ident": team_id}
        return super().get_cache_key(request, view)


class CustomSourceAIBuilderBurstThrottle(_CustomSourceAIBuilderThrottle):
    # Guards against double-submits and frontend retry storms. A human can't naturally beat this —
    # each draft takes 20–60s (several sequential Opus calls).
    scope = "custom_source_ai_builder_burst"
    rate = "5/minute"


class CustomSourceAIBuilderSustainedThrottle(_CustomSourceAIBuilderThrottle):
    # Covers the most intense single-source setup session (paste docs → wrong → tweak auth →
    # re-draft, ~10–15 iterations).
    scope = "custom_source_ai_builder_sustained"
    rate = "20/hour"


class CustomSourceAIBuilderDailyThrottle(_CustomSourceAIBuilderThrottle):
    # Hard backstop against scripted abuse — above this isn't a human setting up sources, and a
    # team can only keep a handful of custom sources anyway.
    scope = "custom_source_ai_builder_daily"
    rate = "50/day"


class PersonalSpendBurstThrottle(PersonalApiKeyOrUserRateThrottle):
    # Burst limit for the personal LLM spend analysis endpoint.
    # ClickHouse-bound; protects against impatient refresh-spamming.
    # Applies to session-auth users too — they are the primary callers.
    scope = "personal_spend_burst"
    rate = "10/minute"


class PersonalSpendSustainedThrottle(PersonalApiKeyOrUserRateThrottle):
    # Sustained limit for the personal LLM spend analysis endpoint.
    scope = "personal_spend_sustained"
    rate = "60/hour"


class PersonalSpendDailyThrottle(PersonalApiKeyOrUserRateThrottle):
    # Daily cap for the personal LLM spend analysis endpoint.
    scope = "personal_spend_daily"
    rate = "200/day"


class LLMPromptPublishBurstRateThrottle(PersonalApiKeyOrUserRateThrottle):
    # Stricter burst limit for publishing prompt versions.
    # This protects against accidental loops or scripted abuse while allowing normal usage.
    scope = "llm_prompt_publish_burst"
    rate = "30/minute"


class LLMPromptFetchRateThrottle(PersonalOrProjectSecretApiKeyRateThrottle):
    # SDK fleets poll prompt fetches on a fixed interval, so the shared sustained budget
    # (4800/hour) rejects steady polling that the burst budget allows. A per-minute-only
    # bucket keeps prompt fetches out of the general API budget, mirroring the dedicated
    # feature_flag_remote_config throttle. Project secret keys get the same budget per key.
    scope = "llm_prompt_fetch"
    rate = "600/minute"


class LLMPromptFetchProjectSecretApiKeyTeamRateThrottle(ProjectSecretApiKeyTeamRateThrottle):
    # One budget for all of a project's secret keys together, the same size as the per-key
    # budget, so creating more keys does not raise a project's total.
    scope = "llm_prompt_fetch_psak_team"
    rate = "600/minute"


class EventValuesBurstThrottle(PersonalApiKeyRateThrottle):
    scope = "event_values_burst"
    rate = "60/minute"


class EventValuesSustainedThrottle(PersonalApiKeyRateThrottle):
    scope = "event_values_sustained"
    rate = "300/hour"


class UserPasswordResetThrottle(UserOrEmailRateThrottle):
    scope = "user_password_reset"
    rate = "6/day"


class CodeBasedVerificationThrottle(UserOrEmailRateThrottle):
    scope = "code_based_verification"
    rate = "6/20minutes"

    def get_cache_key(self, request, view):
        # An unproven IdP subject must not spend another subject's or a password login's budget.
        # Session state also prevents request-body email changes from minting fresh buckets per guess.
        from posthog.helpers.two_factor_session import code_based_verifier

        identity = code_based_verifier.get_pending_budget_identity(request)
        if identity:
            ident = hashlib.sha256(identity.encode()).hexdigest()
            return self.cache_format % {"scope": self.scope, "ident": ident}

        return super().get_cache_key(request, view)


class CodeBasedVerificationResendThrottle(CodeBasedVerificationThrottle):
    scope = "code_based_verification_resend"
    rate = "1/minute"


class TwoFactorThrottle(UserOrEmailRateThrottle):
    """
    Rate limiting for TOTP and passkey verification during 2FA login.
    Uses the pending 2FA user ID from session to throttle per-user.
    Backup codes count against TwoFactorBackupCodeThrottle instead, so a user who runs out of
    authenticator attempts can still recover with a backup code.
    """

    scope = "two_factor"
    rate = "6/20minutes"

    def applies_to(self, request) -> bool:
        from posthog.helpers.two_factor_session import is_backup_code_attempt

        token = request.data.get("token") if isinstance(request.data, dict) else None
        return not is_backup_code_attempt(token)

    def get_cache_key(self, request, view):
        if not self.applies_to(request):
            return None

        user_id = request.session.get("user_authenticated_but_no_2fa")
        if user_id:
            ident = hashlib.sha256(str(user_id).encode()).hexdigest()
            return self.cache_format % {"scope": self.scope, "ident": ident}

        return super().get_cache_key(request, view)


class TwoFactorBackupCodeThrottle(TwoFactorThrottle):
    scope = "two_factor_backup_code"
    rate = "6/20minutes"

    def applies_to(self, request) -> bool:
        return not super().applies_to(request)


class UserAuthenticationThrottle(UserOrEmailRateThrottle):
    scope = "user_authentication"
    rate = "5/minute"

    def allow_request(self, request, view):
        # only throttle non-GET requests
        if request.method == "GET":
            return True

        # only throttle if attempting to change current password
        if "current_password" not in request.data:
            return True

        return super().allow_request(request, view)


class UserEmailVerificationThrottle(UserOrEmailRateThrottle):
    scope = "user_email_verification"
    rate = "6/day"


class VerifyEmailIPThrottle(IPThrottle):
    """Aggregate cap per source, so rotating target uuids cannot multiply the per-account budget."""

    scope = "verify_email_ip"
    rate = "30/hour"


class UserVerifyEmailThrottle(UserOrEmailRateThrottle):
    scope = "user_verify_email"
    rate = "6/20minutes"

    def get_cache_key(self, request, view):
        # Key on the target user's uuid from the request body. The endpoint is unauthenticated,
        # so the base class would key on IP and let a distributed guesser spread attempts across
        # addresses. Per-target keying caps the guess budget for one account. The Redis attempt
        # counter is the hard limit underneath.
        target_uuid = request.data.get("uuid") if isinstance(request.data, dict) else None
        if target_uuid:
            try:
                # Canonicalize first: uuid.UUID accepts case-insensitive, hyphen-free, brace, and
                # urn:uuid forms of one value, so hashing the raw text would mint a fresh bucket per
                # spelling and let a caller sidestep the per-target limit. Fall back to the raw text
                # (never raise from a cache key) when it isn't a parseable UUID.
                key_source = str(uuid.UUID(str(target_uuid)))
            except (ValueError, AttributeError, TypeError):
                key_source = str(target_uuid)
            ident = hashlib.sha256(key_source.encode()).hexdigest()
            return self.cache_format % {"scope": self.scope, "ident": ident}

        return super().get_cache_key(request, view)


class OnboardingDelegationThrottle(UserRateThrottle):
    # Delegation sends PostHog-branded emails to caller-supplied recipients, so we cap it tightly
    # to prevent a compromised admin session (or a misbehaving integration) from using the endpoint
    # as a spam cannon.
    scope = "onboarding_delegation"
    rate = "10/hour"


class OnboardingSkipThrottle(UserRateThrottle):
    # Each skip call opens an atomic transaction, may delete a delegation invite (firing
    # signals), and queues an analytics event. Cap repeated calls so a misbehaving client
    # can't churn the user row and the activity log.
    scope = "onboarding_skip"
    rate = "30/hour"


class SetupWizardGatewayTokenRateThrottle(SimpleRateThrottle):
    """Derives the per-user, per-program mint bucket. `reserve_wizard_mint` counts it.

    Its own namespace, so a mint never spends the wizard query allowance.
    """

    # Assigned by SimpleRateThrottle.__init__ from the parsed rate.
    num_requests: int
    duration: int

    scope = "wizard_gateway_token"

    def get_rate(self):
        if settings.DEBUG:
            return "1000/week"
        return "5/week"

    def parse_rate(self, rate):
        """DRF's period map stops at days. A week is spelled out rather than
        written as 7 days so the rate reads as what it is everywhere it is logged."""
        if isinstance(rate, str) and rate.endswith("/week"):
            return int(rate.split("/")[0]), 7 * 24 * 60 * 60
        return super().parse_rate(rate)

    def allow_request(self, request, view):
        """Always admit; the ceiling is the view's atomic reservation.

        A read here and a charge after the mint would sit a whole mint round trip
        apart, so parallel requests would all see the same free slot. This class
        now only derives the identity, and `reserve_wizard_mint` owns the count.
        Errors are swallowed: this is a load-shedding gate, and it must fail open.
        """
        return True

    def get_cache_key(self, request, view):
        """The per-user bucket identity. Read by the view's reservation.

        Keyed on the user alone, not (user, program): caps do not pool across a
        run's tokens, so a per-program key hands each program its own quota and
        the per-account ceiling becomes the tier times the program count. One
        bucket per account is the only aggregate bound. Spray is unaffected:
        program_unknown is refused before the reservation, so invented names
        never reach this counter.
        """
        # request.user is anonymous here: the viewset authenticates sessions only and
        # the bearer is checked in the action body, after throttling. get_ident would
        # then key on the caller-chosen X-Forwarded-For, so resolve the token and fall
        # back to the trusted proxy chain's client IP.
        ident = None
        try:
            result = OAuthAccessTokenAuthentication().authenticate(request)
        except Exception:
            # A bad bearer must not become a 500; the action rejects it a moment later.
            result = None
        if result is not None:
            user, _ = result
            if user is not None:
                ident = f"user:{user.pk}"
        if ident is None:
            ident = f"ip:{get_trusted_client_ip(request) or 'unknown'}"
        # nosemgrep: python.flask.security.audit.directly-returned-format-string.directly-returned-format-string
        return f"throttle_wizard_gateway_token_{hashlib.sha256(ident.encode()).hexdigest()}"


def reserve_wizard_mint(request, view, limit: int | None = None) -> str | None:
    """Atomically consume one of this user's weekly mints across all programs, or raise.

    `limit` replaces the throttle's weekly count; None keeps the configured rate.

    Called immediately before the mint, after every gate, so a request refused by a
    gate spends nothing, while parallel requests cannot all slip under the ceiling
    the way a read-then-charge throttle lets them. A mint that then fails keeps its
    slot unless the failure proves no token was issued; see refund_wizard_mint.

    Returns the counter it charged so the refund targets that exact key. Recomputing
    the window at refund time would decrement the next window's counter for a request
    spanning the boundary, handing out a free slot.

    Fails open on a cache error: this bounds spend that the per-token cap and the
    wallet also bound, and a Redis blip must not turn a minted token into a 500.
    """
    throttle = SetupWizardGatewayTokenRateThrottle()
    if throttle.rate is None:
        return None
    try:
        key = throttle.get_cache_key(request, view)
        if key is None:
            return None
        window = int(time.time()) // throttle.duration
        counter = f"{key}:{window}"
        cache.add(counter, 0, timeout=throttle.duration)
        try:
            count = cache.incr(counter)
        except ValueError:
            # The key vanished between add and incr, so the incr wrote nothing.
            # Persist the charge as the window's first rather than leaving it
            # implicit: the counter this returns is refundable, and a handle for a
            # charge that was never stored would debit a concurrent request's slot.
            cache.set(counter, 1, timeout=throttle.duration)
            count = 1
    except Exception as e:
        capture_exception(e)
        return None
    if count > (throttle.num_requests if limit is None else limit):
        raise exceptions.Throttled(detail="This account has used its weekly wizard run limit. Try again next week.")
    return counter


def refund_wizard_mint(counter: str | None) -> None:
    """Return a reserved mint slot after a failure that issued no token.

    Only for failures that prove the gateway holds nothing: refunding one it did
    mint would let a user exceed the weekly ceiling. Swallows cache errors so a
    refund can never turn the 503 the caller is already answering into a 500.
    """
    if counter is None:
        return
    try:
        cache.decr(counter)
    except ValueError:
        # The window that owned the charge is gone, so there is nothing to return.
        pass
    except Exception as e:
        # A lost refund costs the user a slot until the window rolls, and looks
        # identical to a moot one; the sibling reserve reports its errors the same way.
        capture_exception(e)


class SetupWizardCloudRunOutcomeAwareThrottle(UserRateThrottle):
    """Counts a user's recent wizard cloud RUNS (not requests), excluding failed and cancelled ones.

    Each cloud run provisions a Modal sandbox and runs an LLM agent, so the cap must stay hard — but
    counting raw requests locks users out after a run fails or gets cancelled, exactly when they need
    to retry. Run outcomes change after the request, so this counts run rows in the DB at request
    time instead of DRF's cache-side request history. Requests that boot no sandbox (validation
    errors, missing GitHub integration, 429s from a sibling throttle) consume no quota — DRF
    evaluates every throttle on every request, so a cache-side counter would silently charge
    rejected requests.

    These DB counts are read-then-create and can be raced by parallel requests, so they are the
    user-facing soft limits; the hard ceiling on sandbox boots is the atomic per-request attempt
    reservation inside the cloud_run view itself.
    """

    # Assigned by SimpleRateThrottle.__init__ from the parsed rate; the stubs don't declare them.
    num_requests: int
    duration: int

    def allow_request(self, request: "Request", view: "APIView") -> bool:
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            # cloud_run requires IsAuthenticated; anything else is rejected by permissions.
            return True
        # DRF evaluates both sibling throttles on every request; memoizing on the request keeps
        # that at one DB read per distinct window instead of one per throttle.
        memo = getattr(request, "_wizard_run_times_memo", None)
        if memo is None:
            memo = {}
            setattr(request, "_wizard_run_times_memo", memo)  # noqa: B010 — dynamic attr the stubs don't know
        if self.duration not in memo:
            # Deferred: rate_limit is core and imports at module scope would pull the tasks
            # product into every process's import path.
            from products.tasks.backend.facade.api import recent_wizard_cloud_run_times  # noqa: PLC0415

            memo[self.duration] = recent_wizard_cloud_run_times(
                user.pk, timezone.now() - timedelta(seconds=self.duration)
            )
        self._recent_run_times = memo[self.duration]
        return len(self._recent_run_times) < self.num_requests

    def wait(self) -> float | None:
        run_times = getattr(self, "_recent_run_times", None)
        if not run_times:
            return None
        return max((run_times[0] + timedelta(seconds=self.duration) - timezone.now()).total_seconds(), 0)


class SetupWizardCloudRunBurstRateThrottle(SetupWizardCloudRunOutcomeAwareThrottle):
    scope = "wizard_cloud_run_burst"
    rate = "2/hour"


class SetupWizardCloudRunSustainedRateThrottle(SetupWizardCloudRunOutcomeAwareThrottle):
    scope = "wizard_cloud_run_day"
    rate = "5/day"


class SymbolSetUploadBurstRateThrottle(PersonalApiKeyRateThrottle):
    scope = "symbol_set_upload_burst"
    rate = "1200/minute"


class BreakGlassSustainedThrottle(UserOrEmailRateThrottle):
    # Throttle class that can be applied when a bug is causing too many requests to hit and an endpoint, e.g. a bug in the frontend hitting an endpoint in a loop
    # Prefer making a subclass of this for specific endpoints, and setting a scope
    rate = "75/hour"


class _CountedWidgetThrottle(SimpleRateThrottle):
    """Each widget view has a bucket per widget session (or client IP) and a bucket per widget token, and a 429
    response does not say which one is empty. The counter records the scope so that dashboards can tell them apart."""

    def allow_request(self, request: "Request", view: "APIView") -> bool:
        allowed = super().allow_request(request, view)
        if not allowed:
            # WidgetAuthentication returns the team as request.auth, because widget requests have no user
            team_id = getattr(request.auth, "id", None)
            route = get_route_from_path(getattr(request, "path", None))
            RATE_LIMIT_EXCEEDED_COUNTER.labels(team_id=team_id, scope=self.scope, path=route, route=route).inc()
        return allowed


class WidgetUserBurstThrottle(_CountedWidgetThrottle):
    """Rate limit per widget_session_id or IP for POST/GET requests."""

    scope = "widget_user_burst"
    rate = "30/minute"

    def get_cache_key(self, request, view):
        # Throttle by widget_session_id if available, otherwise by IP
        widget_session_id = request.data.get("widget_session_id") or request.query_params.get("widget_session_id")
        if widget_session_id:
            ident = hashlib.sha256(widget_session_id.encode()).hexdigest()
        else:
            ident = self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class _WidgetTeamTokenThrottle(_CountedWidgetThrottle):
    rate = "3600/hour"

    def get_cache_key(self, request: "Request", view: "APIView") -> str:
        if not self.scope:
            raise NotImplementedError("Set scope on WidgetTeamPollThrottle or WidgetTeamWriteThrottle")
        token = request.headers.get("X-Conversations-Token", "")
        if token:
            ident = hashlib.sha256(token.encode()).hexdigest()
        else:
            ident = self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class WidgetTeamPollThrottle(_WidgetTeamTokenThrottle):
    """Do not assign this to POST views. A shared bucket lets background list
    polling 429 ticket creates."""

    scope = "widget_team_poll"


class WidgetTeamWriteThrottle(_WidgetTeamTokenThrottle):
    """Keep this off GET poll views so list and message polling cannot exhaust it."""

    scope = "widget_team_write"


class WidgetUploadIPThrottle(_CountedWidgetThrottle):
    """Rate limit widget file uploads per client IP, separately for each widget token.

    The key ignores widget_session_id, because a client chooses that value and can send a new one
    with each upload. It holds the token, so uploads to one team's widget cannot use up the
    bucket of another team's customers behind the same address.
    """

    scope = "widget_upload_ip"
    rate = "20/minute"

    @staticmethod
    def client_address(request: "Request") -> str:
        """The address to limit an upload by.

        A client can send any X-Forwarded-For value, so the forwarded address counts only when the
        trusted proxy chain vouches for it. Otherwise the limit applies to the connecting peer.
        """
        from posthog.utils import get_trusted_client_ip

        return get_trusted_client_ip(request) or request.META.get("REMOTE_ADDR") or ""

    def get_cache_key(self, request: "Request", view: "APIView") -> str:
        token_digest = hashlib.sha256(request.headers.get("X-Conversations-Token", "").encode()).hexdigest()
        return self.cache_format % {"scope": self.scope, "ident": f"{token_digest}:{self.client_address(request)}"}


WIDGET_POLL_THROTTLES = (WidgetUserBurstThrottle, WidgetTeamPollThrottle)
WIDGET_WRITE_THROTTLES = (WidgetUserBurstThrottle, WidgetTeamWriteThrottle)


class SymbolSetUploadSustainedRateThrottle(PersonalApiKeyRateThrottle):
    scope = "symbol_set_upload_sustained"
    rate = "12000/hour"


class MCPOAuthBurstThrottle(UserRateThrottle):
    scope = "mcp_oauth_burst"
    rate = "10/minute"


class MCPOAuthSustainedThrottle(UserRateThrottle):
    scope = "mcp_oauth_sustained"
    rate = "50/hour"


class MCPOAuthRedirectBurstThrottle(SimpleRateThrottle):
    """IP-based rate limit for the public oauth_redirect endpoint."""

    scope = "mcp_oauth_redirect_burst"
    rate = "5/minute"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class MCPOAuthRedirectSustainedThrottle(SimpleRateThrottle):
    """IP-based rate limit for the public oauth_redirect endpoint."""

    scope = "mcp_oauth_redirect_sustained"
    rate = "50/hour"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class MCPProxyBurstThrottle(UserRateThrottle):
    scope = "mcp_proxy_burst"
    rate = "60/minute"


class MCPProxySustainedThrottle(UserRateThrottle):
    scope = "mcp_proxy_sustained"
    rate = "600/hour"


class RestoreRequestThrottle(SimpleRateThrottle):
    """Rate limit restore link requests per email hash to prevent abuse."""

    scope = "widget_restore_request"
    rate = "3/hour"

    def get_cache_key(self, request, view):
        # Throttle by email hash
        email = request.data.get("email", "") if isinstance(request.data, dict) else ""
        if email:
            ident = hashlib.sha256(email.lower().strip().encode()).hexdigest()
        else:
            ident = self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class RestoreRedeemThrottle(SimpleRateThrottle):
    """Rate limit restore token redemption per IP to prevent brute force."""

    scope = "widget_restore_redeem"
    rate = "10/minute"

    def get_cache_key(self, request, view):
        # Throttle by IP
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class _SharedLinkAtomicThrottle(SimpleRateThrottle):
    """
    Rate limit requests to a shared link, counted atomically per link rather than per caller.

    Deliberately not a PersonalApiKeyRateThrottle subclass: this must apply even when the
    RATE_LIMIT_ENABLED instance setting is off. Keyed on the share link rather than the caller
    so rotating source addresses doesn't hand out a fresh budget. Subclasses set `scope` and
    `rate`; each gets its own counter since the cache key includes `scope`.
    """

    # Assigned by SimpleRateThrottle.__init__ from the parsed rate; the stubs don't declare them.
    num_requests: int
    duration: int

    def allow_request(self, request: "Request", view: "APIView") -> bool:
        # Only POSTs cost budget - every viewer of a link shares one bucket, so counting
        # ordinary page loads would lock out a popular share.
        if request.method != "POST":
            return True

        self.key = self.get_cache_key(request, view)

        # A counter incremented in place, rather than SimpleRateThrottle's read-modify-write of a
        # timestamp list: that reads the history, appends, and writes it back, so submissions
        # arriving together each observe a below-limit history and overwrite one another. Guessing
        # in parallel would then slip past the cap this throttle exists to enforce.
        self.cache.add(self.key, 0, self.duration)
        try:
            count = self.cache.incr(self.key)
        except ValueError:
            # The window expired between the add and the incr, so this request starts the next one.
            self.cache.set(self.key, 1, self.duration)
            count = 1

        return count <= self.num_requests

    def wait(self) -> float:
        # allow_request keeps a counter rather than the timestamp history SimpleRateThrottle.wait
        # reads, so retry after the whole window instead.
        return float(self.duration)

    def get_cache_key(self, request: "Request", view: "APIView") -> str:
        # File extensions ("<token>.json") address the same share, so they share a bucket
        access_token = (view.kwargs.get("access_token") or "").split(".")[0]
        ident = hashlib.sha256(access_token.encode()).hexdigest() if access_token else self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class SharePasswordVolumeThrottle(_SharedLinkAtomicThrottle):
    """
    Caps total share-password POST volume per link, regardless of whether the password is right.

    Runs automatically via throttle_classes, ahead of any password hashing, so a flood of
    submissions can't burn unbounded CPU on password checks before SharePasswordThrottle -
    which only meters wrong guesses - ever gets consulted. Sized loosely so a share handed to a
    large group doesn't trip it under normal use.
    """

    scope = "share_password_volume"
    rate = "60/minute"


class SharePasswordThrottle(_SharedLinkAtomicThrottle):
    """
    Meters wrong share-password guesses per link.

    Called manually from the view, and only charged on a wrong guess: a correct password always
    succeeds, so one attacker flooding wrong guesses can't lock out every other viewer of the
    same link. SharePasswordVolumeThrottle bounds the total POST rate this depends on.
    """

    scope = "share_password"
    rate = "10/minute"


class RunSavedQueryRateThrottle(PersonalApiKeyRateThrottle):
    # Rate limit running a saved query per saved query per team.
    # Prevents agents from running the same query repeatedly without reason.
    scope = "saved_query"
    rate = "10/minute"

    def get_cache_key(self, request, view):
        team_id = self.safely_get_team_id_from_view(view)
        pk = view.kwargs.get("pk", "")
        if team_id and pk:
            return self.cache_format % {"scope": self.scope, "ident": f"{team_id}_{pk}"}
        return super().get_cache_key(request, view)


class MaterializationRateThrottle(PersonalApiKeyRateThrottle):
    # Rate limit materialization toggle actions (materialize / revert) per saved query per team.
    # Prevents agents from thrashing materialization state on the same query.
    scope = "materialization"
    rate = "5/hour"

    def get_cache_key(self, request, view):
        team_id = self.safely_get_team_id_from_view(view)
        pk = view.kwargs.get("pk", "")
        if team_id and pk:
            return self.cache_format % {"scope": self.scope, "ident": f"{team_id}_{pk}"}
        return super().get_cache_key(request, view)


class SubscriptionTestDeliveryThrottle(PersonalApiKeyOrUserRateThrottle):
    # Rate limit manual test deliveries of subscriptions.
    #
    # The viewset already returns 409 for concurrent deliveries on the same
    # subscription, but that per-subscription dedupe does not stop a caller
    # rotating across many subscriptions to spam real email / Slack / webhook
    # recipients, nor does it stop a caller minting extra personal API keys
    # and splitting traffic across them.
    #
    # Keyed per team (not per personal API key, not per subscription) so
    # neither rotating subscriptions nor rotating API keys bypasses the limit.
    # Intentionally overrides get_cache_key — sibling throttles
    # (RunSavedQueryRateThrottle, MaterializationRateThrottle) use "{team_id}_{pk}",
    # but we want a single team-wide bucket, so we drop pk.
    #
    # Extends PersonalApiKeyOrUserRateThrottle (not PersonalApiKeyRateThrottle)
    # so the limit applies to every authenticated caller — personal API keys,
    # OAuth access tokens (the MCP OAuth flow forwards bearer tokens that are
    # not personal API keys), and session-cookie UI users. The sibling
    # throttles only target PATs because they gate expensive read work; for
    # this endpoint the real-world side-effect blast radius means we want
    # every auth method covered.
    scope = "subscription_test_delivery"
    rate = "10/minute"

    def get_cache_key(self, request, view):
        team_id = self.safely_get_team_id_from_view(view)
        if team_id:
            return self.cache_format % {"scope": self.scope, "ident": f"team_{team_id}"}


class ContextSelectionBurstThrottle(_TeamBucketRateThrottle):
    scope = "context_selection_burst"
    rate = "30/minute"


class ContextSelectionSustainedThrottle(_TeamBucketRateThrottle):
    scope = "context_selection_sustained"
    rate = "300/hour"


class ContextSelectionTaskThrottle(PersonalApiKeyOrUserRateThrottle):
    """Caps prepare calls per sandbox task, whether or not the task is eligible for selection.

    The project-wide selection limits count only eligible selections, so this per-task ceiling is
    what stops one looping sandbox from holding the shared request slots or flooding outcome events.
    """

    scope = "context_selection_task"
    rate = "30/minute"

    def get_cache_key(self, request: "Request", view: "APIView") -> str:
        access_token = getattr(getattr(request, "successful_authenticator", None), "access_token", None)
        ident = getattr(access_token, "sandbox_task_id", None) or request.user.pk or self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class TaskRunChartRenderThrottle(PersonalApiKeyOrUserRateThrottle):
    # A chart render holds a worker for up to 90s, so it needs a far lower ceiling than the
    # ClickHouse throttles. Keyed per team so rotating API keys doesn't split the bucket.
    scope = "task_run_chart_render"
    rate = "10/minute"

    def get_cache_key(self, request, view):
        team_id = self.safely_get_team_id_from_view(view)
        if team_id:
            return self.cache_format % {"scope": self.scope, "ident": f"team_{team_id}"}


class AlertTestDeliveryThrottle(PersonalApiKeyOrUserRateThrottle):
    scope = "alert_test_delivery"
    rate = "10/minute"

    def get_cache_key(self, request, view):
        team_id = self.safely_get_team_id_from_view(view)
        if team_id:
            return self.cache_format % {"scope": self.scope, "ident": f"team_{team_id}"}


def _is_llm_alert_simulation(request) -> bool:
    """Whether an alert simulation request would make a billable model call: the AI and forecast detectors do.

    Reads the same field the simulate serializer parses. A form-encoded body carries
    ``detector_config`` as a JSON string that the serializer's JSONField decodes later, so
    the string form is decoded here too; otherwise it would slip past the throttle.
    """
    data = request.data
    if not hasattr(data, "get"):
        return False
    detector_config = data.get("detector_config")
    if isinstance(detector_config, str):
        try:
            detector_config = json.loads(detector_config)
        except ValueError:
            return False
    return isinstance(detector_config, dict) and detector_config.get("type") in ("llm", "forecast")


class _AlertLLMSimulationThrottle(PersonalApiKeyOrUserRateThrottle):
    """Per-team cap on billable AI and forecast alert simulations.

    Keyed per team so extra API keys or members do not multiply it, and applied to every
    authenticated caller: the generic burst and sustained throttles skip session users, so
    without this a member could preview at whatever rate the browser allows.
    """

    def allow_request(self, request, view):
        if not _is_llm_alert_simulation(request):
            return True
        return super().allow_request(request, view)

    def get_cache_key(self, request, view):
        team_id = self.safely_get_team_id_from_view(view)
        if team_id:
            return self.cache_format % {"scope": self.scope, "ident": f"team_{team_id}"}


class AlertLLMSimulationBurstThrottle(_AlertLLMSimulationThrottle):
    scope = "alert_llm_simulation_burst"
    rate = "10/minute"


class AlertLLMSimulationSustainedThrottle(_AlertLLMSimulationThrottle):
    scope = "alert_llm_simulation_sustained"
    rate = "60/hour"


class AlertLLMSimulationDailyThrottle(_AlertLLMSimulationThrottle):
    scope = "alert_llm_simulation_daily"
    rate = "200/day"


class _OrganizationInviteRateThrottleBase(PersonalApiKeyOrUserRateThrottle):
    # Cap how many organization invites a single organization can create in a
    # given window. A malicious member can otherwise use the invite flow to
    # spam arbitrary email addresses with PostHog-branded invitations, since
    # the target_email is user-controlled.
    #
    # Keyed per organization (not per user, not per personal API key) so the
    # limit cannot be bypassed by rotating keys or by splitting the attack
    # across multiple members of the same org.
    #
    # Counts invites, not requests: the /bulk endpoint accepts up to 20
    # invites per HTTP request, so counting requests would let a caller emit
    # num_requests * 20 invites per window. Subclasses define the window
    # (burst vs sustained); the counting logic lives here.
    def get_cache_key(self, request, view):
        organization_id = self.safely_get_organization_id_from_view(view)
        if organization_id:
            return self.cache_format % {"scope": self.scope, "ident": f"org_{organization_id}"}
        return super().get_cache_key(request, view)

    def allow_request(self, request, view):
        if not is_rate_limit_enabled(round(time.time() / 60)):
            return True

        if self.rate is None:
            return True
        assert self.num_requests is not None
        assert self.duration is not None

        try:
            self.key = self.get_cache_key(request, view)
            if self.key is None:
                return True

            count = _resolve_invite_count(request)
            self.history = self.cache.get(self.key, [])
            self.now = self.timer()

            while self.history and self.history[-1] <= self.now - self.duration:
                self.history.pop()

            if len(self.history) + count > self.num_requests:
                return self.throttle_failure()

            self.history = [self.now] * count + self.history
            self.cache.set(self.key, self.history, self.duration)
            return True
        except Exception as e:
            capture_exception(e)
            return True


def _resolve_invite_count(request) -> int:
    """Count invites being created by this request: 1 for single-create, len(data) for bulk."""
    try:
        data = getattr(request, "data", None)
    except Exception:
        return 1
    if isinstance(data, list):
        return max(1, len(data))
    return 1


class OrganizationInviteBurstThrottle(_OrganizationInviteRateThrottleBase):
    scope = "organization_invite_burst"
    rate = "50/hour"


class OrganizationInviteSustainedThrottle(_OrganizationInviteRateThrottleBase):
    scope = "organization_invite_sustained"
    rate = "200/day"


class GitHubRepositoryRefreshThrottle(PersonalApiKeyOrUserRateThrottle):
    # Rate limit manual GitHub repository cache refreshes.
    #
    # This endpoint can trigger a live GitHub API sync, so we key the throttle
    # per team to avoid bypass via rotated API keys, sessions, or integrations.
    scope = "github_repository_refresh"
    rate = "10/minute"

    def get_cache_key(self, request, view):
        team_id = self.safely_get_team_id_from_view(view)
        if team_id:
            return self.cache_format % {"scope": self.scope, "ident": f"team_{team_id}"}
        return super().get_cache_key(request, view)


class PushTokenImportThrottle(PersonalApiKeyOrUserRateThrottle):
    # Keyed per team, so a large migration cannot flood ingestion by spreading calls across keys.
    scope = "push_token_import"
    rate = "60/minute"

    def get_cache_key(self, request, view):
        team_id = self.safely_get_team_id_from_view(view)
        if team_id:
            return self.cache_format % {"scope": self.scope, "ident": f"team_{team_id}"}
        return super().get_cache_key(request, view)


class EmailSenderCreateThrottle(PersonalApiKeyOrUserRateThrottle):
    # A new sender domain creates an identity at the email provider, which caps identities per region for
    # all customers together. Keyed per organization, so new projects or keys do not add to the budget.
    scope = "email_sender_create"
    rate = "20/hour"

    def get_cache_key(self, request, view):
        organization_id = self.safely_get_organization_id_from_view(view)
        if organization_id:
            return self.organization_key(organization_id)
        return super().get_cache_key(request, view)

    def allow_for_organization(self, organization_id: str) -> bool:
        """Count a sender created outside a request, such as by an import, against the same budget."""
        assert self.num_requests is not None and self.duration is not None
        self.key = self.organization_key(organization_id)
        self.history = self.cache.get(self.key, [])
        self.now = self.timer()
        while self.history and self.history[-1] <= self.now - self.duration:
            self.history.pop()
        if len(self.history) >= self.num_requests:
            return False
        return self.throttle_success()

    def organization_key(self, organization_id: str) -> str:
        return self.cache_format % {"scope": self.scope, "ident": f"organization_{organization_id}"}


class PostHogConnectionForwardThrottle(PersonalApiKeyOrUserRateThrottle):
    # Rate limit the synchronous PostHog-connection forward proxy. Each forward holds an API worker
    # open while it round-trips to another cell, so a burst of concurrent forwards to a slow target
    # can tie workers up. Inheriting PersonalApiKeyOrUserRateThrottle throttles every auth method this
    # endpoint accepts (session, personal API key, OAuth), not just personal keys. Keyed per
    # connection so one connection's traffic can't starve another the same user created.
    scope = "posthog_connection_forward"
    rate = "60/minute"

    def get_cache_key(self, request, view):
        ident = request.user.pk if request.user and request.user.is_authenticated else self.get_ident(request)
        pk = view.kwargs.get("pk")
        return self.cache_format % {"scope": self.scope, "ident": f"{ident}:{pk}"}


class HealthIssueRefreshThrottle(PersonalApiKeyOrUserRateThrottle):
    scope = "health_issue_refresh"
    rate = "1/5minutes"

    def parse_rate(self, rate):
        if rate is None:
            return (None, None)
        num, period = rate.split("/")
        if period.endswith("minutes"):
            return (int(num), int(period[:-7]) * 60)
        return super().parse_rate(rate)

    def get_cache_key(self, request, view):
        team_id = self.safely_get_team_id_from_view(view)
        if team_id:
            return self.cache_format % {"scope": self.scope, "ident": f"team_{team_id}"}
        return super().get_cache_key(request, view)


class ToolbarOAuthRefreshThrottle(IPThrottle):
    """Rate limit the unauthenticated toolbar OAuth refresh endpoint by IP."""

    scope = "toolbar_oauth_refresh"
    rate = "30/minute"


class EmailVerifyDomainThrottle(UserRateThrottle):
    scope = "email_verify_domain"
    rate = "6/minute"


class EmailSendTestThrottle(UserRateThrottle):
    scope = "email_send_test"
    rate = "6/minute"


class EmailForwardingChallengeThrottle(UserRateThrottle):
    scope = "email_forwarding_challenge"
    rate = "6/minute"


class ComposeTicketBurstThrottle(UserRateThrottle):
    scope = "compose_ticket_burst"
    rate = "30/minute"


class ComposeTicketSustainedThrottle(UserRateThrottle):
    scope = "compose_ticket_sustained"
    rate = "180/hour"


class TicketAiRerunBurstThrottle(UserRateThrottle):
    scope = "ticket_ai_rerun_burst"
    rate = "10/minute"


class TicketAiRerunSustainedThrottle(UserRateThrottle):
    scope = "ticket_ai_rerun_sustained"
    rate = "60/hour"


class TicketNoteBurstThrottle(UserRateThrottle):
    """
    Private notes get their own bucket, so an agent writing notes cannot use up the compose
    budget that the same user needs for customer replies.
    """

    scope = "ticket_note_burst"
    rate = "10/minute"


class TicketNoteSustainedThrottle(UserRateThrottle):
    scope = "ticket_note_sustained"
    rate = "60/hour"


class TicketIssueTrackerBurstThrottle(UserRateThrottle):
    """
    Searching and creating tracker issues spend the integration's quota with the provider, which other
    PostHog features share. The default throttles skip session users, so this bucket counts every caller.
    """

    scope = "ticket_issue_tracker_burst"
    rate = "60/minute"


class TicketIssueTrackerSustainedThrottle(UserRateThrottle):
    scope = "ticket_issue_tracker_sustained"
    rate = "600/hour"


class TicketTagsBurstThrottle(UserRateThrottle):
    """
    The ticket tag list counts every caller per user. The default throttles only count personal API
    keys, so OAuth and session callers would otherwise run its aggregate query without a budget.
    """

    scope = "ticket_tags_burst"
    rate = "60/minute"


class TicketTagsSustainedThrottle(UserRateThrottle):
    scope = "ticket_tags_sustained"
    rate = "600/hour"


class TeamsAdminGraphThrottle(UserRateThrottle):
    """
    Protect the bot's per-tenant Graph API quota. The TeamsTeamsView /
    TeamsChannelsView / TeamsInstallAppView / TeamsSelectChannelView endpoints
    each proxy directly to Graph on every request; a misbehaving admin client
    could otherwise drive the bot's Graph app-wide quota and get us throttled
    out for an entire tenant.
    """

    scope = "teams_admin_graph"
    rate = "60/minute"


class TeamsEventWebhookThrottle(IPThrottle):
    """
    Rate limit the unauthenticated Bot Framework inbound webhook by IP.
    """

    scope = "teams_event_webhook"
    rate = "300/minute"


class TeamsOAuthCallbackThrottle(IPThrottle):
    """
    Rate limit the unauthenticated Teams OAuth callback endpoint by IP.
    """

    scope = "teams_oauth_callback"
    rate = "30/minute"


class SupportSlackOAuthCallbackThrottle(IPThrottle):
    """
    Rate limit the unauthenticated support Slack OAuth callback endpoint by IP.
    """

    scope = "support_slack_oauth_callback"
    rate = "30/minute"


class BatchExportsCountRowsSustainedRateThrottle(PersonalApiKeyOrUserRateThrottle):
    scope = "batch_exports_count_rows_sustained"
    rate = "120/hour"


class BatchExportsCountRowsBurstRateThrottle(PersonalApiKeyOrUserRateThrottle):
    scope = "batch_exports_count_rows_burst"
    rate = "20/minute"


class WarehouseMigrationCrawlThrottle(_TeamBucketRateThrottle):
    """Creating or refreshing a warehouse migration starts a full read of the vendor account on the
    metadata worker. One project-wide bucket, so new keys or members cannot multiply the crawls."""

    scope = "warehouse_migration_crawl"
    rate = "20/hour"


class WarehouseMigrationUploadStartThrottle(_TeamBucketRateThrottle):
    """Starting an uploaded warehouse migration creates a migration row. One project-wide bucket bounds how many
    rows any caller can create."""

    scope = "warehouse_migration_upload_start"
    rate = "20/hour"


class WarehouseMigrationUploadThrottle(_TeamBucketRateThrottle):
    """Each upload of warehouse migration connections loads, plans again and rewrites the stored snapshot under the
    migration row lock. The budget sits far above an agent that sends batches one after another."""

    scope = "warehouse_migration_upload"
    rate = "60/minute"
