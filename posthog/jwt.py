import hashlib
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any

from django.conf import settings

import jwt
from cryptography.hazmat.primitives import serialization

# For JWTs a third party signs with keys it publishes. Asymmetric signatures only: an HMAC
# family would let anyone holding the published key sign with it as a shared secret, and
# "none" carries no signature at all.
ASYMMETRIC_SIGNING_ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"]

JWT_ALGORITHM = "HS256"


class PosthogJwtAudience(Enum):
    UNSUBSCRIBE = "posthog:unsubscribe"
    EXPORTED_ASSET = "posthog:exported_asset"
    IMPERSONATED_USER = "posthog:impersonted_user"
    DELEGATED_USER = "posthog:delegated_user"
    EXPORT_RENDERER = "posthog:export_renderer"
    LIVESTREAM = "posthog:livestream"
    LIVESTREAM_AUTHORIZATION = "posthog:livestream:authorization"
    SHARING_PASSWORD_PROTECTED = "posthog:sharing_password_protected"
    RECORDING_API = "posthog:recording_api"
    RECORDING_API_STAFF = "posthog:recording_api:staff"
    REPLAY_PROXY = "posthog:replay_proxy"
    REPLAY_BLOCKS = "posthog:replay:blocks"
    WORKFLOWS_RESCHEDULE_PARKED = "posthog:workflows:reschedule_parked"
    WORKFLOWS_CANCEL_INVOCATIONS = "posthog:workflows:cancel_invocations"
    WORKFLOWS_CANCEL_BATCH = "posthog:workflows:cancel_batch"
    WORKFLOWS_MANUAL_RUN = "posthog:workflows:manual_run"
    WORKFLOWS_STEP_RESUME = "posthog:workflows:step_resume"
    WORKFLOWS_SEND_TRANSACTIONAL_EMAIL = "posthog:workflows:send_transactional_email"
    WORKFLOWS_RESUME_BATCH = "posthog:workflows:resume_batch"
    WORKFLOWS_SCHEDULED_RUNS = "posthog:workflows:scheduled_runs"
    CREDENTIALS_SERVICE = "posthog:credentials_service"
    CREDENTIALS_SERVICE_INTEGRATIONS = "posthog:credentials_service:integrations"
    TASKS_CREATE = "posthog:tasks:create"
    AGENT_EGRESS_REGISTRY = "posthog:agent_egress_registry"
    AGENT_EGRESS_CREDENTIALS = "posthog:agent_egress_credentials"
    AGENT_EGRESS_GITHUB = "posthog:agent_egress_github"
    CUSTOMER_TASKS_CREATE = "posthog:customer-tasks:create"
    WORKFLOW_SCOUT_RUN = "posthog:workflows:scout_run"
    WORKFLOW_CLASSIFY = "posthog:workflows:classify"
    WORKFLOW_VISION_REQUEST = "posthog:workflows:vision_request"
    WORKFLOW_ADD_TO_STATIC_COHORT = "posthog:workflows:add_to_static_cohort"
    WORKFLOW_MESSAGE_OPT_OUT = "posthog:workflows:message_opt_out"
    WORKFLOW_SLACK_DM_TEAM_MEMBER = "posthog:workflows:slack_dm_team_member"
    CDP_LIQUID_VALIDATE = "posthog:cdp:liquid_validate"
    CONVERSATIONS_TICKETS = "posthog:conversations:tickets"
    CUSTOMER_ANALYTICS_ACCOUNTS = "posthog:customer_analytics:accounts"
    SECURITY_HUB_RULES = "posthog:security_hub:rules"
    SECURITY_HUB_INTERNAL = "posthog:security_hub:internal"
    CONNECTOR_GATEWAY = "posthog:connector_gateway"


def signing_key_fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:16]


# Links that leave PostHog in an email or a shared URL can sign with their own key list. Once a
# link type's list is set, the keys in it verify that link type only, and never a token of another
# audience, such as an impersonation token. An empty list keeps the link type on JWT_SIGNING_KEY.
_LINK_SIGNING_KEY_SETTINGS: dict[PosthogJwtAudience, str] = {
    PosthogJwtAudience.UNSUBSCRIBE: "UNSUBSCRIBE_LINK_SIGNING_KEYS",
    PosthogJwtAudience.EXPORTED_ASSET: "EXPORT_LINK_SIGNING_KEYS",
    PosthogJwtAudience.SHARING_PASSWORD_PROTECTED: "SHARING_LINK_SIGNING_KEYS",
}


def _link_signing_keys(audience: PosthogJwtAudience) -> list[str]:
    setting_name = _LINK_SIGNING_KEY_SETTINGS.get(audience)
    if setting_name is None:
        return []
    return [key for key in getattr(settings, setting_name) if key]


def _signing_key(audience: PosthogJwtAudience) -> str:
    link_keys = _link_signing_keys(audience)
    return link_keys[0] if link_keys else settings.JWT_SIGNING_KEY


def _verification_keys(audience: PosthogJwtAudience) -> list[str]:
    return _link_signing_keys(audience) or [settings.JWT_SIGNING_KEY, *settings.JWT_SIGNING_KEY_FALLBACKS]


def encode_jwt(
    payload: dict, expiry_delta: timedelta, audience: PosthogJwtAudience, signing_key: str | None = None
) -> str:
    """
    Create a JWT ensuring that the correct audience and signing token is used.

    `signing_key` overrides the fleet-wide JWT_SIGNING_KEY with a per-audience key, so a
    leak of one audience's key cannot mint tokens for another. New service-to-service
    audiences should always pass one.
    """
    if not isinstance(audience, PosthogJwtAudience):
        raise Exception("Audience must be in the list of PostHog-supported audiences")

    return jwt.encode(
        {
            **payload,
            "exp": datetime.now(tz=UTC) + expiry_delta,
            "aud": audience.value,
        },
        signing_key or _signing_key(audience),
        algorithm=JWT_ALGORITHM,
    )


def decode_jwt(token: str, audience: PosthogJwtAudience, verification_keys: list[str] | None = None) -> dict[str, Any]:
    last_error: jwt.InvalidSignatureError | None = None
    for key in verification_keys if verification_keys is not None else _verification_keys(audience):
        try:
            return jwt.decode(token, key, audience=audience.value, algorithms=[JWT_ALGORITHM])
        except jwt.InvalidSignatureError as error:
            last_error = error

    raise last_error or jwt.InvalidSignatureError("Signature verification failed")


def get_oidc_verification_keys() -> list[Any]:
    """Every public key that may have signed a still-valid OIDC/ID-JAG token: the
    active signing key plus any keys mid-rotation (the inactive keys also published
    in the JWKS). A token minted under a key being rotated out keeps verifying until
    it expires, instead of breaking the moment the active key is swapped.
    """
    pems = (
        getattr(settings, "OIDC_RSA_PRIVATE_KEY", None),
        *(getattr(settings, "OIDC_RSA_PRIVATE_KEYS_INACTIVE", None) or []),
    )
    return list(_public_keys_from_pems(tuple(pem for pem in pems if pem)))


# Parsing a private key validates it, which is slow enough to matter on every request a stateless
# token authenticates, so the keys are parsed once. The PEMs they came from are kept to notice a change
# of settings, such as a key rotation or a test that overrides the keys.
_loaded_public_keys: tuple[tuple[str, ...], tuple[Any, ...]] | None = None


def _public_keys_from_pems(pems: tuple[str, ...]) -> tuple[Any, ...]:
    global _loaded_public_keys
    if _loaded_public_keys is None or _loaded_public_keys[0] != pems:
        keys = tuple(serialization.load_pem_private_key(pem.encode(), password=None).public_key() for pem in pems)
        _loaded_public_keys = (pems, keys)
    return _loaded_public_keys[1]
