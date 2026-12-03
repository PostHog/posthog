import time
from dataclasses import field as dataclass_field
from functools import cached_property
from hashlib import sha256
from typing import TYPE_CHECKING, Any, cast
from unicodedata import category, normalize
from urllib.parse import quote, urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.http import QueryDict

import jwt
import idna
import structlog
import redis.exceptions as redis_exceptions
from prometheus_client import Counter, Histogram
from requests import HTTPError, RequestException, Response, Timeout
from social_core.backends.open_id_connect import OpenIdConnectAuth
from social_core.exceptions import AuthConnectionError, AuthException, AuthFailed, AuthMissingParameter, AuthTokenError
from social_core.storage import PartialMixin, UserProtocol
from social_core.strategy import HttpResponseProtocol
from urllib3.util import Timeout as Urllib3Timeout

from posthog.constants import AvailableFeature
from posthog.dataclasses import frozen
from posthog.helpers.email_utils import email_domain
from posthog.helpers.sso import is_sso_reauth_begin, validate_idp_partial
from posthog.models.identity_provider_config import IdentityProviderConfig
from posthog.redis import get_client
from posthog.security.pinned_requests import SSRFBlockedError, pinned_session

if TYPE_CHECKING:
    from social_django.strategy import DjangoStrategy

BasicAuthCredentials = tuple[str, str]

logger = structlog.get_logger("posthog.auth.oidc")
OIDC_REQUEST_FAILURES = Counter(
    "posthog_oidc_request_failures_total",
    "OIDC requests that failed before authentication could continue.",
    labelnames=["phase", "failure_category"],
)
OIDC_REQUEST_DURATION = Histogram(
    "posthog_oidc_request_duration_seconds",
    "OIDC request duration.",
    labelnames=["phase"],
)

# 30 minutes is probably enough. I think all IdPs have a max lifetime of 1-10 minutes for codes.
OIDC_AUTHORIZATION_CODE_CACHE_TTL_SECONDS = 60 * 30

# Upper bound on the redirect leg from building the authorization URL to the callback. The IdP's
# own code lifetime is usually shorter; this only bounds IdPs that issue long-lived codes.
OIDC_AUTHENTICATION_TTL_SECONDS = 30 * 60


OIDC_FETCH_TIMEOUT_SECONDS = 10
OIDC_ISSUER_LOGIN_CANDIDATE_LIMIT = 16
AUTHORIZATION_RESPONSE_ISS_SUPPORTED = "authorization_response_iss_parameter_supported"


@frozen
class OIDCClientCredentials:
    client_id: str
    client_secret: str = dataclass_field(repr=False)

    def as_tuple(self) -> BasicAuthCredentials:
        return self.client_id, self.client_secret


class MultitenantOIDCAuth(OpenIdConnectAuth):
    DEFAULT_USE_PKCE = True
    JWT_DECODE_OPTIONS = {"require": ["iss", "sub", "aud", "exp", "iat", "nonce"]}
    authentication_started_at: int | None = None
    _authorization_login_hint: str | None = None

    def auth_complete(self, *args: Any, **kwargs: Any) -> UserProtocol | HttpResponseProtocol | None:
        started_at = self.strategy.session_get("oidc_started_at")
        # Absent means the flow did not start here (for example a partial pipeline continuation), so
        # there is no leg to bound and the IdP's own code lifetime still applies.
        if isinstance(started_at, int) and time.time() - started_at >= OIDC_AUTHENTICATION_TTL_SECONDS:
            self._log_validation_failure("authorization_expired")
            raise AuthFailed(self, "This sign-in took too long. Start it again.")
        self.authentication_started_at = int(time.time())
        if self.data.get("error") or "denied" in self.data:
            self.validate_state()
        return super().auth_complete(*args, **kwargs)

    def validate_state(self) -> str | None:
        state = super().validate_state()
        self._validate_authorization_response_issuer()
        return state

    def _validate_authorization_response_issuer(self) -> None:
        discovery = self.discovery_document
        expected_issuer = discovery["issuer"]
        initiated_issuer = self.strategy.session_get("oidc_authorization_issuer")
        required = discovery.get(AUTHORIZATION_RESPONSE_ISS_SUPPORTED, False) or self.strategy.session_get(
            "oidc_authorization_iss_required", False
        )
        issuers = (
            self.data.getlist("iss")
            if isinstance(self.data, QueryDict)
            else [self.data["iss"]]
            if "iss" in self.data
            else []
        )
        if initiated_issuer is not None and initiated_issuer != expected_issuer:
            self._log_validation_failure("issuer_changed")
            raise AuthFailed(self, "Your sign-in provider changed. Start the sign-in again.")
        if not issuers and required:
            self._log_validation_failure("issuer_missing")
            raise AuthFailed(self, "Your sign-in provider did not identify itself. Start the sign-in again.")
        if issuers and issuers != [expected_issuer]:
            self._log_validation_failure("issuer_mismatch")
            raise AuthFailed(self, "The sign-in response came from a different provider. Start the sign-in again.")

    def _log_validation_failure(self, reason: str) -> None:
        logger.warning(
            "oidc_validation_failed",
            reason=reason,
            identity_provider_config_id=self.strategy.session_get("oidc_config_id"),
            organization_id=self.strategy.session_get("oidc_organization_id"),
        )

    def _normalized_authorization_code(self) -> str | None:
        """Canonicalize the replay key while preserving the provider code's existing whitespace trim."""
        code = self.data.get("code")
        if not isinstance(code, str):
            return None
        stripped = code.strip()
        self.data["code"] = stripped
        folded = normalize("NFKC", normalize("NFKC", stripped).casefold())
        significant = "".join(char for char in folded if category(char)[0] in "LMN")
        return significant or folded or None

    def _claim_authorization_code(self, code: str) -> None:
        """Refuse an authorization code that already reached the callback.

        An authorization code is single-use. The first callback claims it so a later replay cannot
        redeem it twice. The key is global because the config is not trusted until the token
        exchange.
        """
        key = f"oidc_authorization_code:{sha256(code.encode()).hexdigest()}"
        try:
            claimed = get_client().set(key, 1, nx=True, ex=OIDC_AUTHORIZATION_CODE_CACHE_TTL_SECONDS)
        except redis_exceptions.RedisError as error:
            # Fail closed: without the cache a replay cannot be detected, so the login cannot proceed.
            logger.warning("oidc_authorization_code_cache_unavailable", exc_info=error)
            raise AuthFailed(self, "OIDC login is temporarily unavailable. Try again in a moment.") from error
        if not claimed:
            self._log_validation_failure("authorization_code_already_claimed")
            raise AuthFailed(self, "This sign-in link has already been used. Start the sign-in again.")

    def auth_complete_params(self, state: str | None = None) -> dict[str, Any]:
        self._normalized_authorization_code()
        return super().auth_complete_params(state)

    def request_access_token(self, *args: Any, **kwargs: Any) -> dict[Any, Any]:
        code = self._normalized_authorization_code()
        if code:
            self._claim_authorization_code(code)
        return super().request_access_token(*args, **kwargs)

    def continue_pipeline(self, partial: PartialMixin) -> UserProtocol | HttpResponseProtocol | None:
        validate_idp_partial(self, partial)
        return super().continue_pipeline(partial)

    @staticmethod
    def _email_matches_config(email: str, config: IdentityProviderConfig) -> bool:
        domain = email_domain(email)
        if domain is None:
            return False
        try:
            return idna.encode(domain, uts46=True, transitional=False).rstrip(b".") in {
                idna.encode(allowed, uts46=True, transitional=False).rstrip(b".")
                for allowed in config.organization_domains.filter(verified_at__isnull=False).values_list(
                    "domain", flat=True
                )
            }
        except UnicodeError:
            return False

    @cached_property
    def identity_provider_config(self) -> IdentityProviderConfig:
        config_id = self.strategy.session_get("oidc_config_id")
        email = self.strategy.session_get("oidc_email")
        issuer = self.strategy.session_get("oidc_login_issuer")
        organization_id = self.strategy.session_get("oidc_organization_id")
        if organization_id is None or (issuer is None and not isinstance(email, str)):
            self._log_validation_failure("login_context_missing")
            raise AuthFailed(self, "OIDC email is not available.")
        configs = IdentityProviderConfig.objects.get_queryset()
        configs = configs.oidc_for_issuer(issuer) if issuer is not None else configs.oidc_for_email(email)
        try:
            config = configs.select_related("organization").get(id=config_id, organization_id=organization_id)
        except (IdentityProviderConfig.DoesNotExist, ValidationError, ValueError):
            self._log_validation_failure("configuration_unavailable")
            raise AuthFailed(self, "OIDC configuration is not available.")
        if not config.has_oidc or not config.organization.is_feature_available(AvailableFeature.OIDC):
            self._log_validation_failure("configuration_disabled")
            raise AuthFailed(self, "OIDC is not available for this organization.")
        if issuer is None and not self._email_matches_config(email, config):
            self._log_validation_failure("login_domain_mismatch")
            raise AuthFailed(self, "The OIDC email domain does not belong to this identity provider configuration.")
        return config

    def _login_parameter(self, name: str) -> str | None:
        if name not in self.data:
            return None
        value = self.data.get(name)
        if not isinstance(value, str) or (isinstance(self.data, QueryDict) and self.data.getlist(name) != [value]):
            raise AuthFailed(self, "The sign-in link contains an invalid parameter.")
        return value

    def _login_issuer(self) -> str | None:
        issuer = self._login_parameter("iss")
        if issuer is not None and (
            not issuer.lower().startswith("https://") or any(character in issuer for character in ("\x00", "?", "#"))
        ):
            raise AuthFailed(self, "The sign-in request must include one HTTPS issuer URL.")
        return issuer

    def _login_hint(self) -> str | None:
        hint = self._login_parameter("login_hint")
        if hint is not None and (not hint.strip() or not hint.isprintable()):
            raise AuthFailed(self, "The sign-in link contains an invalid login hint.")
        return hint

    def _email_login_config(self, email: str) -> IdentityProviderConfig:
        eligible_configs = [
            config
            for config in IdentityProviderConfig.objects.get_queryset()
            .oidc_for_email(email)
            .select_related("organization")
            if config.has_oidc
            and config.organization.is_feature_available(AvailableFeature.OIDC)
            and self._email_matches_config(email, config)
        ]
        if len(eligible_configs) != 1:
            self._log_validation_failure("configuration_not_unique")
            raise AuthFailed(self, "OIDC requires one configured identity provider for this email domain.")
        return eligible_configs[0]

    def _issuer_login_config(self, issuer: str) -> IdentityProviderConfig | None:
        candidates = list(
            IdentityProviderConfig.objects.get_queryset()
            .oidc_for_issuer(issuer)
            .select_related("organization")
            .only("id", "organization_id", "organization__available_product_features")[
                : OIDC_ISSUER_LOGIN_CANDIDATE_LIMIT + 1
            ]
        )
        if len(candidates) <= OIDC_ISSUER_LOGIN_CANDIDATE_LIMIT:
            eligible_configs = [
                config for config in candidates if config.organization.is_feature_available(AvailableFeature.OIDC)
            ]
            if len(eligible_configs) == 1:
                return eligible_configs[0]
            if not eligible_configs:
                raise AuthFailed(self, "OIDC is not available for this issuer.")

        request = cast("DjangoStrategy", self.strategy).request
        if request is not None and is_sso_reauth_begin(request):
            raise AuthFailed(self, "OIDC is not available for this issuer.")
        return None

    def auth_url(self) -> str:
        issuer = self._login_issuer()
        self._authorization_login_hint = self._login_hint() if issuer is not None else None
        email = None
        if issuer is not None:
            config = self._issuer_login_config(issuer)
            if config is None:
                return settings.LOGIN_URL
        else:
            email = self.data.get("email")
            if not email or not isinstance(email, str):
                self._log_validation_failure("login_email_missing")
                raise AuthMissingParameter(self, "email")
            config = self._email_login_config(email)
        self.strategy.session_set("oidc_config_id", str(config.id))
        self.strategy.session_set("oidc_email", email)
        self.strategy.session_set("oidc_login_issuer", issuer)
        self.strategy.session_set("oidc_organization_id", str(config.organization_id))
        self.strategy.session_set("oidc_started_at", int(time.time()))
        url = super().auth_url()
        self.strategy.session_set("oidc_authorization_issuer", self.discovery_document["issuer"])
        self.strategy.session_set(
            "oidc_authorization_iss_required", self.discovery_document.get(AUTHORIZATION_RESPONSE_ISS_SUPPORTED, False)
        )
        logger.info(
            "oidc_sign_in_started",
            identity_provider_config_id=str(config.id),
            organization_id=str(config.organization_id),
        )
        return url

    def auth_extra_arguments(self) -> dict[str, str]:
        arguments = super().auth_extra_arguments()
        hint = self._authorization_login_hint
        if hint is not None:
            # Social Core unquotes the authorization query for strict redirect URI matching.
            arguments["login_hint"] = hint if self.REDIRECT_STATE else quote(hint, safe="")
        return arguments

    def oidc_endpoint(self) -> str:
        return self.identity_provider_config.oidc_issuer_url.rstrip("/")

    def oidc_config(self) -> dict[str, Any]:
        return self.discovery_document

    def get_json(self, url: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            document = cast(object, super().get_json(url, *args, **kwargs))
        except (TypeError, ValueError) as error:
            if not isinstance(error, AuthException):
                self._log_validation_failure("provider_json_invalid")
            raise AuthFailed(self, "The OIDC provider returned invalid JSON.") from error
        if not isinstance(document, dict):
            self._log_validation_failure("provider_json_not_object")
            raise AuthFailed(self, "The OIDC provider returned an invalid JSON document.")
        return document

    @cached_property
    def discovery_document(self) -> dict[str, Any]:
        document = self.get_json(f"{self.oidc_endpoint()}/.well-known/openid-configuration")
        issuer = document.get("issuer")
        configured_issuer = self.identity_provider_config.oidc_issuer_url
        if not isinstance(issuer, str) or issuer.rstrip("/") != configured_issuer.rstrip("/"):
            self._log_validation_failure("discovery_issuer_mismatch")
            raise AuthFailed(self, "The OIDC discovery issuer does not match the configured issuer.")
        if "?" in issuer or "#" in issuer or not issuer.lower().startswith("https://"):
            self._log_validation_failure("discovery_issuer_url_invalid")
            raise AuthFailed(self, "The sign-in provider returned an invalid issuer URL.")
        if not isinstance(document.get(AUTHORIZATION_RESPONSE_ISS_SUPPORTED, False), bool):
            self._log_validation_failure("discovery_issuer_support_invalid")
            raise AuthFailed(self, "The sign-in provider returned invalid issuer support metadata.")
        for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            endpoint = document.get(field)
            if not isinstance(endpoint, str) or urlsplit(endpoint).scheme != "https":
                self._log_validation_failure("discovery_endpoint_invalid")
                raise AuthFailed(self, "OIDC discovery requires HTTPS endpoints.")
        return document

    def _get_client_credentials(self) -> OIDCClientCredentials:
        config = self.identity_provider_config
        return OIDCClientCredentials(
            client_id=config.oidc_client_id,
            client_secret=config.oidc_credentials["client_secret"],
        )

    def get_key_and_secret(self) -> BasicAuthCredentials:
        return self._get_client_credentials().as_tuple()

    def get_jwks_keys(self) -> list[dict[str, Any]]:
        return self.get_remote_jwks_keys()

    def get_remote_jwks_keys(self) -> list[dict[str, Any]]:
        try:
            document = self.request(self.jwks_uri()).json()
        except (TypeError, ValueError) as error:
            raise AuthFailed(self, "The OIDC provider returned invalid JWKS JSON.") from error
        if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
            raise AuthFailed(self, "The OIDC provider returned an invalid JWKS document.")
        if not all(isinstance(key, dict) for key in document["keys"]):
            raise AuthFailed(self, "The OIDC provider returned invalid JWKS keys.")
        return cast(list[dict[str, Any]], document["keys"])

    def find_valid_key(self, id_token: str) -> dict[str, Any] | None:
        try:
            key_id = jwt.get_unverified_header(id_token).get("kid")
            keys = [
                {**key, "alg": "RS256"}
                for key in self.get_jwks_keys()
                if key.get("kty") == "RSA"
                and key.get("alg", "RS256") == "RS256"
                and key.get("use", "sig") == "sig"
                and (key_id is None or key.get("kid") == key_id)
            ]
            return keys[0] if len(keys) == 1 else None
        except (AttributeError, KeyError, TypeError, ValueError, jwt.InvalidTokenError) as error:
            raise AuthTokenError(self, "The OIDC ID token or JWKS is invalid.") from error

    def validate_claims(self, id_token: dict[str, Any]) -> None:
        client_id = self.identity_provider_config.oidc_client_id
        authorized_party = id_token.get("azp")
        audiences = id_token.get("aud")
        if (authorized_party is not None and authorized_party != client_id) or (
            isinstance(audiences, list) and len(audiences) > 1 and authorized_party != client_id
        ):
            raise AuthTokenError(self, "The OIDC authorized party does not match the client ID.")
        super().validate_claims(id_token)

    def _request_phase(self, url: str) -> str:
        if url.endswith("/.well-known/openid-configuration"):
            return "discovery"
        if not hasattr(self, "strategy"):
            return "unknown"
        if url == self.access_token_url():
            return "token"
        if url == self.jwks_uri():
            return "jwks"
        if url == self.userinfo_url():
            return "userinfo"
        return "unknown"

    def _request_failure_category(self, error: RequestException | SSRFBlockedError) -> str:
        if isinstance(error, SSRFBlockedError):
            return "ssrf_blocked"
        if isinstance(error, Timeout):
            return "timeout"
        if isinstance(error, HTTPError):
            return "http_error"
        return "request_error"

    def request(self, url: str, method: str = "GET", *args: Any, **kwargs: Any) -> Response:
        if urlsplit(url).scheme != "https":
            raise AuthFailed(self, "OIDC requires HTTPS endpoints.")
        phase = self._request_phase(url)
        started_at = time.monotonic()
        kwargs["timeout"] = Urllib3Timeout(
            total=OIDC_FETCH_TIMEOUT_SECONDS,
            connect=OIDC_FETCH_TIMEOUT_SECONDS,
            read=OIDC_FETCH_TIMEOUT_SECONDS,
        )
        kwargs["allow_redirects"] = False
        kwargs["stream"] = False
        try:
            with pinned_session(url) as session:
                response = session.request(method, url, *args, **kwargs)
                try:
                    if response.is_redirect:
                        self._log_validation_failure("provider_redirect")
                        raise AuthFailed(self, "OIDC endpoint redirects are not supported.")
                    response.raise_for_status()

                    return response
                finally:
                    response.close()
        except (RequestException, SSRFBlockedError) as error:
            failure_category = self._request_failure_category(error)
            config = self.identity_provider_config
            duration_seconds = time.monotonic() - started_at
            OIDC_REQUEST_FAILURES.labels(phase, failure_category).inc()
            logger.warning(
                "oidc_request_failed",
                phase=phase,
                failure_category=failure_category,
                identity_provider_config_id=str(config.id),
                organization_id=str(config.organization_id),
                duration_seconds=duration_seconds,
            )
            raise AuthConnectionError(self) from error
        finally:
            OIDC_REQUEST_DURATION.labels(phase).observe(time.monotonic() - started_at)

    def user_data(self, access_token: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        id_token = cast(dict[str, Any] | None, self.id_token)
        if id_token is None:
            raise AuthFailed(self, "OIDC did not return a valid ID token.")
        userinfo = super().user_data(access_token, *args, **kwargs)
        if not isinstance(userinfo, dict) or userinfo.get("sub") != id_token.get("sub"):
            raise AuthFailed(self, "The OIDC user does not match the ID token.")
        email = userinfo.get("email")
        if not isinstance(email, str):
            raise AuthFailed(self, "OIDC requires an email address from the identity provider.")
        if not self._email_matches_config(email, self.identity_provider_config):
            raise AuthFailed(self, "The OIDC email domain does not belong to this identity provider configuration.")
        return userinfo

    def get_identity_subject(self, details: dict[str, Any], response: dict[str, Any]) -> str:
        """The provider's stable identifier for this user, which scopes the emailed-code proof."""
        return response["sub"]

    def get_user_id(self, details: dict[str, Any], response: dict[str, Any]) -> str:
        issuer = self.identity_provider_config.oidc_issuer_url.rstrip("/")
        user_id = f"{issuer}:{self.get_identity_subject(details, response)}"
        if len(user_id) > 255:
            raise AuthFailed(self, "The OIDC user identifier is too long.")
        return user_id

    def extra_data(
        self, user: Any, uid: str, response: dict[str, Any], details: dict[str, Any], *args: Any, **kwargs: Any
    ) -> dict:
        return {}
