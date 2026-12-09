"""Custom OIDC issuers: an organization admin trusts their own issuer for trusted workloads, so internal tools
can get short-lived project tokens without the curated providers.

PostHog reads the issuer's OpenID Connect discovery document for its JWKS URL and caches the URL and the key
set as one entry. A policy save reads them, and so does a periodic refresh of every issuer an enabled policy
trusts. The token exchange only reads the cache: it never fetches, so an anonymous caller can't make PostHog
fetch a URL. Its refusals read the same whether or not a project trusts the issuer, but a trusted issuer's token
takes a signature check and policy lookups that an untrusted one doesn't, so response time can still differ.
Every fetch goes through `fetch_json_document`.
"""

import time
import ipaddress
from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from urllib.parse import urlparse

from django.core.cache import caches
from django.db.models import QuerySet

import structlog
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from jwt import PyJWKSet
from prometheus_client import Counter

from posthog.constants import AvailableFeature
from posthog.models import Team, User
from posthog.models.workload_trust_policy import WorkloadTrustPolicy
from posthog.permissions import posthog_feature_flag_enabled
from posthog.security.json_documents import (
    JSONDocumentError,
    JSONDocumentFetchError,
    fetch_json_document,
    https_document_url_error,
    url_without_query,
)
from posthog.security.pinned_requests import SSRFBlockedError
from posthog.security.url_validation import UNRESOLVED_HOST_REASON
from posthog.workload_identity.providers import (
    CUSTOM_OIDC,
    MIN_RSA_KEY_BITS,
    WorkloadProvider,
    custom_oidc_provider,
    get_workload_provider_by_issuer,
    key_published_for_signing,
    normalize_issuer,
)

CUSTOM_OIDC_ISSUERS_FLAG = "workload-custom-oidc-issuers"
ISSUER_MAX_LENGTH = 255
DISCOVERY_PATH = "/.well-known/openid-configuration"
DISCOVERY_MAX_DOCUMENT_SIZE = 64 * 1024
DISCOVERY_FETCH_TIMEOUT_SECONDS = 5
# How often the refresh reads every trusted issuer, so a key the issuer adds starts verifying, and a key it
# removes stops verifying, within this long.
REFRESH_INTERVAL_SECONDS = 5 * 60
# Rides out one missed refresh. After that the exchange refuses the issuer's tokens until a read succeeds, so a
# key the issuer withdrew can't keep verifying while the issuer is unreachable.
ISSUER_CACHE_TTL_SECONDS = 2 * REFRESH_INTERVAL_SECONDS
_ISSUER_CACHE_PREFIX = "workload_custom_issuer:"
# Apart from the cache entries, so no issuer URL's entry can share a key with another issuer's lock.
_READ_LOCK_PREFIX = "workload_custom_issuer_read_lock:"
# A save reads the issuer synchronously, so these cap how many request workers saves can hold, failed ones too.
SAVE_READS_PER_ORGANIZATION_PER_MINUTE = 10
SAVE_READS_PER_MINUTE = 100
_SAVE_READS_PREFIX = "workload_custom_issuer_save_reads:"
# The refresh reads every trusted issuer every few minutes, so this caps the refresh work one organization causes.
MAX_ISSUERS_PER_ORGANIZATION = 10
# A save waits for the issuer's two fetches, so this caps the web workers one organization's saves hold at once.
SAVE_READS_IN_FLIGHT_PER_ORGANIZATION = 2
READ_WAIT_POLL_SECONDS = 0.5
# Outlasts both fetches' deadlines, so a slot a crashed request held frees itself.
SAVE_READ_SLOT_SECONDS = 60
_SAVE_READ_SLOT_PREFIX = "workload_custom_issuer_save_read_slot:"

logger = structlog.get_logger(__name__)

# The writer, never a replica: an exchange that read a replica lagging behind a refresh could still verify with a
# key the issuer withdrew.
cache = caches["organization_access"]

# No issuer label, because each organization picks its own issuer URLs. The refresh_failed log names the issuer.
REFRESH_OUTCOME_COUNTER = Counter(
    "posthog_workload_custom_issuer_refresh_total",
    "Reads of a trusted custom OIDC issuer by the refresh job. no_answer keeps the cached keys, refused drops them, "
    "and busy means another read of the issuer was running.",
    labelnames=["outcome"],
)
EXCHANGE_WITHOUT_KEYS_COUNTER = Counter(
    "posthog_workload_custom_issuer_exchange_without_keys_total",
    "Token exchanges for a trusted custom OIDC issuer that had no keys to verify with. not_read means no read is "
    "cached, and no_keys means the last read refused the issuer's documents or found no keys.",
    labelnames=["reason"],
)


class CustomIssuerError(Exception):
    """The issuer can't be trusted as configured. The message is safe to show to the admin and the caller.
    `transient` marks a read that got no answer from the issuer, as opposed to an answer PostHog refused."""

    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient


def custom_issuer_url_error(issuer: str) -> str | None:
    """Why `issuer` can't be a custom issuer, or None. A string-only check, with no DNS lookup."""
    error = https_document_url_error(issuer, what="Issuer")
    if error:
        return error
    if len(issuer) > ISSUER_MAX_LENGTH:
        return f"Issuer can be at most {ISSUER_MAX_LENGTH} characters long."
    # Postgres refuses a NUL in a query parameter, so one would turn the policy lookup into a server error.
    if not issuer.isprintable():
        return "Issuer must not contain control characters."
    parsed = urlparse(issuer)
    # Checked on the text, because urlparse reports an empty query or fragment for a trailing "?" or "#", which
    # would swallow the discovery path appended to the issuer.
    if "?" in issuer or "#" in issuer or parsed.params:
        return "Issuer must not contain a query string or a fragment."
    host = parsed.hostname or ""
    if not host:
        return "Issuer must name a host."
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return "Issuer must name a host, not an IP address."
    # Deferred because `posthog.api.oauth` imports its views, which import the token exchange, which imports this
    # module.
    from posthog.api.oauth.cimd import is_throwaway_host  # noqa: PLC0415

    # Whoever can write to the host serves the discovery document, which picks the keys PostHog trusts.
    if is_throwaway_host(issuer):
        return "Issuer must be on a domain you control, not a tunnel, paste or public storage host."
    provider = get_workload_provider_by_issuer(issuer)
    if provider is not None:
        # The registry provider pins the claims that keep other accounts' workloads out.
        return f"This is {provider.name}'s issuer. Choose {provider.name} as the provider instead."
    return None


def custom_issuers_unavailable_reason(team: Team, distinct_id: str) -> str | None:
    """Why the project can't add or change custom issuer policies, or None when it can."""
    if not team.organization.is_feature_available(AvailableFeature.CUSTOM_OIDC_ISSUERS):
        return "Custom OIDC issuers aren't included in this organization's plan."
    if not posthog_feature_flag_enabled(
        CUSTOM_OIDC_ISSUERS_FLAG, distinct_id, organization_id=team.organization_id, team_id=team.id
    ):
        return "Custom OIDC issuers aren't available for this organization yet."
    return None


def _issuer_cache_key(issuer: str) -> str:
    return f"{_ISSUER_CACHE_PREFIX}{issuer}"


def _no_answer(error: BaseException) -> bool:
    """Whether a document fetch failed in a way a retry can fix, so the cached keys stay: no answer, a timeout, a
    rate limit or a server error. A DNS lookup that timed out or failed counts, unlike one that found no such host.
    A redirect, a missing document or any other answer from the issuer counts as its answer."""
    if isinstance(error, JSONDocumentFetchError):
        status = error.status_code
        return (
            status is None
            or status in (HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_MANY_REQUESTS)
            or status >= HTTPStatus.INTERNAL_SERVER_ERROR
        )
    cause = error.__cause__
    return isinstance(cause, SSRFBlockedError) and str(cause) == UNRESOLVED_HOST_REASON and not cause.host_not_found


def _fetch_jwks_uri(issuer: str) -> str:
    try:
        document, _ = fetch_json_document(
            f"{issuer}{DISCOVERY_PATH}",
            what="The issuer's discovery document",
            max_size=DISCOVERY_MAX_DOCUMENT_SIZE,
            timeout_seconds=DISCOVERY_FETCH_TIMEOUT_SECONDS,
            user_agent="PostHog-Workload-Identity/1.0",
        )
    except JSONDocumentError as e:
        # One message for a host that doesn't resolve and one that resolves to a blocked address, so a save can't
        # be used to test names against PostHog's DNS. `_no_answer` still tells them apart for the cache.
        message = (
            "The issuer's discovery document could not be reached at a public address."
            if isinstance(e.__cause__, SSRFBlockedError)
            else f"{e}."
        )
        raise CustomIssuerError(message, transient=_no_answer(e)) from e

    # OpenID Connect Discovery requires the document to name exactly the issuer it was fetched for, so a
    # document copied from another issuer can't lend that issuer's keys to this one.
    if normalize_issuer(str(document.get("issuer") or "")) != issuer:
        raise CustomIssuerError(f"The issuer's discovery document must set issuer to {issuer}.")
    jwks_uri = document.get("jwks_uri")
    if not isinstance(jwks_uri, str):
        raise CustomIssuerError("The issuer's discovery document has no jwks_uri.")
    error = https_document_url_error(jwks_uri, what="The discovery document's jwks_uri")
    if error:
        raise CustomIssuerError(f"{error}.")
    return jwks_uri


def _read_issuer(issuer: str) -> dict | None:
    """Read the issuer's discovery document and keys, cache both as one entry, and return it. Returns None without
    reading when another read of the issuer is running. An empty key set is a successful read, so an issuer can
    withdraw every key. A read the issuer didn't answer raises and leaves the cached entry to expire on its own.
    A read the issuer answered with a document PostHog refuses raises too, and replaces the cached keys with an
    empty set, because PostHog no longer knows which keys the issuer stands behind."""
    # Deferred because `posthog.api.oauth` imports its views, which import the token exchange, which imports this
    # module.
    from posthog.api.oauth.client_assertion import (  # noqa: PLC0415
        JWKS_FETCH_TIMEOUT_SECONDS,
        ClientAssertionError,
        JWKSUnavailableError,
        fetch_jwks,
    )

    # One read per issuer at a time, and the entry is written before the lock is released, so an older read
    # can't overwrite a newer one. The lock outlasts both fetches' total deadlines, each twice its timeout.
    lock = f"{_READ_LOCK_PREFIX}{issuer}"
    if not cache.add(lock, True, timeout=(DISCOVERY_FETCH_TIMEOUT_SECONDS + JWKS_FETCH_TIMEOUT_SECONDS) * 3):
        return None
    jwks_uri: str | None = None
    try:
        try:
            jwks_uri = _fetch_jwks_uri(issuer)
            try:
                jwks = fetch_jwks(jwks_uri, max_keys=CUSTOM_OIDC.jwks_max_keys)
            except ClientAssertionError as e:
                # A key set fetch wraps every document error, so the cause tells a refused answer from no answer.
                raise CustomIssuerError(
                    f"PostHog couldn't use the issuer's signing keys at {url_without_query(jwks_uri)}: {e}.",
                    transient=isinstance(e, JWKSUnavailableError)
                    and e.__cause__ is not None
                    and _no_answer(e.__cause__),
                ) from e
        except CustomIssuerError as e:
            # Keys from a URL the issuer no longer names aren't its keys anymore, even when the new URL didn't
            # answer.
            cached = cache.get(_issuer_cache_key(issuer))
            moved = jwks_uri is not None and isinstance(cached, dict) and cached.get("jwks_uri") != jwks_uri
            if not e.transient or moved:
                cache.set(
                    _issuer_cache_key(issuer), {"jwks_uri": "", "jwks": {"keys": []}}, timeout=ISSUER_CACHE_TTL_SECONDS
                )
            raise
        signing_keys, short_rsa_key = _signing_keys(jwks)
        # The cache holds only keys a save would accept, so a key the issuer adds later can't be used to verify
        # unless it meets the same floors. The counts tell a save what was dropped.
        entry = {
            "jwks_uri": jwks_uri,
            "jwks": {"keys": signing_keys},
            "published_keys": len(jwks.get("keys") or []),
            "short_rsa_key": short_rsa_key,
        }
        cache.set(_issuer_cache_key(issuer), entry, timeout=ISSUER_CACHE_TTL_SECONDS)
    finally:
        cache.delete(lock)
    return entry


def _signing_keys(jwks: dict) -> tuple[list[dict], bool]:
    """The keys in `jwks` an exchange may verify with: published for signing, and RSA keys at least
    MIN_RSA_KEY_BITS long. Also whether a short RSA key was dropped. PyJWKSet already drops keys it can't parse."""
    if not jwks.get("keys"):
        return [], False
    signing_keys: list[dict] = []
    short_rsa_key = False
    for key in PyJWKSet.from_dict(jwks).keys:
        if not key_published_for_signing(key._jwk_data):
            continue
        if isinstance(key.key, RSAPublicKey) and key.key.key_size < MIN_RSA_KEY_BITS:
            short_rsa_key = True
            continue
        signing_keys.append(key._jwk_data)
    return signing_keys, short_rsa_key


def _within_budget(key: str, limit: int) -> bool:
    """Count one use against a budget that resets every minute."""
    for _ in range(2):
        cache.add(key, 0, timeout=60)
        try:
            return cache.incr(key) <= limit
        except ValueError:
            # The minute ended between the two calls. Start the next minute with `add` again rather than `set`,
            # which would overwrite uses another save already counted.
            continue
    return True


def _trusted_policies() -> QuerySet[WorkloadTrustPolicy]:
    return WorkloadTrustPolicy.objects.unscoped().filter(provider=CUSTOM_OIDC.key, enabled=True)


def custom_issuer_policy_live(team: Team, author: User | None) -> bool:
    """Whether a policy by `author` in `team` is live: the organization is active and has the plan feature, and the
    rollout reaches the author. A deactivated organization keeps its stored policies, so it is checked here, the
    way permissions read it: only False is deactivated."""
    organization = team.organization
    return (
        organization.is_active is not False
        and organization.is_feature_available(AvailableFeature.CUSTOM_OIDC_ISSUERS)
        and custom_issuer_rollout_reaches_author(team, author)
    )


class _PolicyOwnerLiveness:
    """`custom_issuer_policy_live` for a project and a policy author, checked once per pair. The refresh reads the
    distinct (issuer, project, author) rows instead of every policy, so an organization that makes many policies,
    or loses the plan feature or the rollout while it has them, adds no work per policy."""

    def __init__(self) -> None:
        self._answers: dict[tuple[int, int | None], bool] = {}

    def __call__(self, team_id: int, author_id: int | None) -> bool:
        key = (team_id, author_id)
        if key not in self._answers:
            # A project deleted since the rows were read counts as not live, so one deletion can't stop the sweep.
            team = (
                Team.objects.select_related("organization")
                .only("id", "organization__id", "organization__is_active", "organization__available_product_features")
                .filter(pk=team_id)
                .first()
            )
            author = User.objects.only("id", "distinct_id", "email").filter(pk=author_id).first() if author_id else None
            self._answers[key] = team is not None and custom_issuer_policy_live(team, author)
        return self._answers[key]


def _issuer_is_trusted(issuer: str) -> bool:
    """Whether a live, enabled policy still trusts the issuer, checked before a queued refresh fetches it."""
    live = _PolicyOwnerLiveness()
    owners = _trusted_policies().filter(issuer=issuer).order_by().values_list("team_id", "created_by_id").distinct()
    return any(live(team_id, author_id) for team_id, author_id in owners.iterator())


def trusted_custom_issuers() -> list[str]:
    """Every issuer an enabled policy trusts whose organization still has the plan feature and the rollout,
    which the refresh reads. An organization that lost either makes PostHog fetch nothing more."""
    live = _PolicyOwnerLiveness()
    issuers: set[str] = set()
    owners = _trusted_policies().order_by().values_list("issuer", "team_id", "created_by_id").distinct()
    for issuer, team_id, author_id in owners.iterator(chunk_size=500):
        if issuer not in issuers and live(team_id, author_id):
            issuers.add(issuer)
    return sorted(issuers)


@contextmanager
def _save_read_slot(organization_id: str) -> Iterator[bool]:
    """Hold one of the organization's save-read slots, or yield False when all are taken. A slot is taken before
    any network request, so a refused save costs no worker time."""
    for slot in range(SAVE_READS_IN_FLIGHT_PER_ORGANIZATION):
        key = f"{_SAVE_READ_SLOT_PREFIX}{organization_id}:{slot}"
        if cache.add(key, True, timeout=SAVE_READ_SLOT_SECONDS):
            try:
                yield True
            finally:
                cache.delete(key)
            return
    yield False


def check_issuer_quota(issuer: str, *, organization_id: str, policy_id: str | None = None) -> None:
    """Refuse an issuer that would take the organization past its limit. `policy_id` names the policy being
    edited, whose old issuer doesn't count."""
    organization_policies = _trusted_policies().filter(team__organization_id=organization_id)
    if policy_id is not None:
        organization_policies = organization_policies.exclude(pk=policy_id)
    others = set(organization_policies.order_by().values_list("issuer", flat=True).distinct())
    if issuer not in others and len(others) >= MAX_ISSUERS_PER_ORGANIZATION:
        raise CustomIssuerError(
            f"Your organization already trusts {MAX_ISSUERS_PER_ORGANIZATION} issuers, the most it can. Turn off "
            "the policies for an issuer you no longer use, then save again."
        )


def _read_issuer_when_free(issuer: str) -> dict | None:
    """Read the issuer, first waiting for a read of it that the refresh or another save started. The save doesn't
    report that read, because it would tell this organization that another one trusts the issuer. A read ends
    within both fetches' total deadlines, each twice its timeout, so the wait is that long at most."""
    # Deferred for the same import cycle as in `_read_issuer`.
    from posthog.api.oauth.client_assertion import JWKS_FETCH_TIMEOUT_SECONDS  # noqa: PLC0415

    waits = int(2 * (DISCOVERY_FETCH_TIMEOUT_SECONDS + JWKS_FETCH_TIMEOUT_SECONDS) / READ_WAIT_POLL_SECONDS)
    for _ in range(waits + 1):
        entry = _read_issuer(issuer)
        if entry is not None:
            return entry
        time.sleep(READ_WAIT_POLL_SECONDS)
    return None


def check_custom_issuer(issuer: str, *, organization_id: str, policy_id: str | None = None) -> None:
    """Read the issuer's discovery document and keys now, past the cache. An admin learns about a broken issuer
    when they save the policy rather than when a workload first asks for a token, and a key the issuer removed
    stops verifying once the policy is saved."""
    check_issuer_quota(issuer, organization_id=organization_id, policy_id=policy_id)
    if not _within_budget(f"{_SAVE_READS_PREFIX}{organization_id}", SAVE_READS_PER_ORGANIZATION_PER_MINUTE):
        raise CustomIssuerError(
            "Your organization checked too many issuers in the last minute. Wait a minute, then save again."
        )
    with _save_read_slot(organization_id) as acquired:
        if not acquired:
            raise CustomIssuerError(
                "Your organization is already checking other issuers. Wait a moment, then save again."
            )
        # Charged once the organization holds a slot, so its refused attempts can't use up every organization's
        # budget.
        if not _within_budget(f"{_SAVE_READS_PREFIX}all", SAVE_READS_PER_MINUTE):
            raise CustomIssuerError("PostHog is checking too many issuers right now. Wait a minute, then save again.")
        entry = _read_issuer_when_free(issuer)
    if entry is None:
        raise CustomIssuerError("PostHog couldn't check this issuer in time. Wait a minute, then save again.")
    if not entry.get("published_keys"):
        raise CustomIssuerError(
            f"The issuer publishes no signing keys at {url_without_query(entry['jwks_uri'])}. Publish a key, then save "
            "again."
        )
    if entry.get("short_rsa_key"):
        raise CustomIssuerError(
            f"The issuer publishes an RSA key shorter than {MIN_RSA_KEY_BITS} bits at "
            f"{url_without_query(entry['jwks_uri'])}. Replace it with a longer key, then save again."
        )
    if not entry["jwks"]["keys"]:
        raise CustomIssuerError(
            f"The issuer publishes keys at {url_without_query(entry['jwks_uri'])}, but none for signing. Publish a "
            "key with use sig, then save again."
        )


def refresh_custom_issuer(issuer: str) -> None:
    """Read one trusted issuer again, so exchanges, which only read the cache, see the keys it publishes now.
    Skipped when no live policy trusts the issuer anymore, which can change while the job waits in the queue, and
    when the issuer no longer passes the URL rules, such as a host added to the throwaway list after the save."""
    if custom_issuer_url_error(issuer) is not None or not _issuer_is_trusted(issuer):
        return
    try:
        entry = _read_issuer(issuer)
    except CustomIssuerError as e:
        REFRESH_OUTCOME_COUNTER.labels(outcome="no_answer" if e.transient else "refused").inc()
        logger.warning("workload_custom_issuer_refresh_failed", issuer=issuer, error=str(e))
        return
    REFRESH_OUTCOME_COUNTER.labels(outcome="busy" if entry is None else "ok").inc()


def _cached_issuer(issuer: str) -> dict | None:
    cached = cache.get(_issuer_cache_key(issuer))
    return cached if isinstance(cached, dict) else None


def custom_issuer_rollout_reaches(team: Team, policy: WorkloadTrustPolicy) -> bool:
    """Whether the rollout flag is on for the author of the policy a token matched, so turning it off stops
    exchanges for policies that already exist."""
    return custom_issuer_rollout_reaches_author(team, policy.created_by)


def custom_issuer_rollout_reaches_author(team: Team, author: User | None) -> bool:
    """Whether the rollout flag is on for a policy author. Evaluated locally, so an exchange makes no network
    call."""
    return posthog_feature_flag_enabled(
        CUSTOM_OIDC_ISSUERS_FLAG,
        str(author.distinct_id) if author else str(team.organization_id),
        organization_id=team.organization_id,
        team_id=team.id,
        person_properties={"email": author.email} if author else None,
        only_evaluate_locally=True,
    )


def custom_issuer_names_subject(team: Team, issuer: str, subject: str) -> bool:
    """Whether an enabled policy in the project trusts `subject` from `issuer`, and the rollout flag is on for
    its author."""
    policies = (
        WorkloadTrustPolicy.objects.for_team(team.id)
        .filter(provider=CUSTOM_OIDC.key, issuer=normalize_issuer(issuer), subject=subject, enabled=True)
        .select_related("created_by")
    )
    return any(custom_issuer_rollout_reaches(team, policy) for policy in policies)


def custom_issuer_provider_for(team: Team, issuer: str) -> WorkloadProvider | None:
    """The provider that verifies a token from `issuer` for this project, with the issuer's cached keys, or None
    when the project doesn't trust the issuer. Raises `CustomIssuerError` when it does but no read of the issuer
    is cached."""
    issuer = normalize_issuer(issuer)
    if custom_issuer_url_error(issuer) is not None:
        return None
    # A deactivated organization keeps its policies, and its workloads' tokens act as its owner, so they stop
    # here. Only False is deactivated, the way permissions read it.
    organization = team.organization
    if organization.is_active is False or not organization.is_feature_available(AvailableFeature.CUSTOM_OIDC_ISSUERS):
        return None
    # Read before the policy lookup, and whether or not a policy trusts the issuer, so a trusted issuer does the
    # same database and cache work as an untrusted one.
    cached = _cached_issuer(issuer)
    trusted = (
        WorkloadTrustPolicy.objects.for_team(team.id)
        .filter(provider=CUSTOM_OIDC.key, issuer=issuer, enabled=True)
        .exists()
    )
    if not trusted:
        return None
    if cached is None:
        EXCHANGE_WITHOUT_KEYS_COUNTER.labels(reason="not_read").inc()
        raise CustomIssuerError("PostHog hasn't read this issuer's signing keys yet.")
    jwks = cached["jwks"] if _key_url_allowed(cached["jwks_uri"]) else {"keys": []}
    if not jwks["keys"]:
        EXCHANGE_WITHOUT_KEYS_COUNTER.labels(reason="no_keys").inc()
    return custom_oidc_provider(issuer, cached["jwks_uri"], jwks)


def _key_url_allowed(jwks_uri: str) -> bool:
    """Whether keys read from `jwks_uri` can still verify. A host added to the throwaway list after the read
    stops its cached keys at once, rather than when the cache entry expires."""
    # Deferred because `posthog.api.oauth` imports its views, which import the token exchange, which imports this
    # module.
    from posthog.api.oauth.cimd import is_throwaway_host  # noqa: PLC0415

    return not is_throwaway_host(jwks_uri)


def custom_issuer_still_publishes(issuer: str, key: dict) -> bool:
    """Whether the issuer's cached keys, read now, still hold `key`."""
    cached = _cached_issuer(normalize_issuer(issuer))
    return cached is not None and _key_url_allowed(cached["jwks_uri"]) and key in cached["jwks"]["keys"]
