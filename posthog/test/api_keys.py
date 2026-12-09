import time

from django.conf import settings
from django.test import Client

from posthog.models import ProjectSecretAPIKey, Team, User
from posthog.models.utils import generate_random_token_secret, hash_key_value, mask_key_value


def create_project_secret_api_key(
    team: Team,
    created_by: User | None = None,
    label: str = "Test key",
    scopes: list[str] | None = None,
    value: str | None = None,
) -> tuple[ProjectSecretAPIKey, str]:
    """Create a PSAK the way the API does (hashed secure_value, masked display value) and
    return it along with the plaintext token, which is never stored. Pass ``value`` to
    build the row the #63111 backfill writes for an existing legacy token."""
    value = value or generate_random_token_secret()
    key = ProjectSecretAPIKey.objects.create(
        team=team,
        label=label,
        secure_value=hash_key_value(value),
        mask_value=mask_key_value(value),
        created_by=created_by,
        scopes=scopes or ["feature_flag:read"],
    )
    return key, value


def reauth_for_key_issue(client: Client) -> None:
    session = client.session
    session[settings.SESSION_KEY_ISSUE_REAUTH_REQUESTED_AT_KEY] = time.time() - 1
    session[settings.SESSION_LAST_REAUTH_AT_KEY] = time.time()
    session.save()
