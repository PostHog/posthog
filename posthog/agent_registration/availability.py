from django.conf import settings

from posthog.agent_registration import tokens
from posthog.models.oauth import oidc_signing_key_configured


def registration_enabled() -> bool:
    # A claim ends in an OAuth access token, and its OAuth application can't be saved without the OIDC signing key.
    return settings.AGENT_ANONYMOUS_REGISTRATION_ENABLED and tokens.keys_configured() and oidc_signing_key_configured()
