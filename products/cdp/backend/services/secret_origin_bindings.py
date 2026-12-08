"""Authorization on save for secret inputs: a value the person typed resets its origin binding.

The plugin server learns the binding's origins from sends of the config named in `learn_version`,
and refuses a send to any other origin, so only a typed value may ever reopen learning. A value
recovered from storage (the read-back mask, a draft publish, a revision restore) or filled in from
a schema default was never typed in the request, and must leave the binding as it is.
"""

import hmac
import hashlib
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.utils import timezone

import structlog
import posthoganalytics

from posthog.models.scoping import team_scope

from products.cdp.backend.models.secret_origin_binding import SecretOriginBinding
from products.cdp.backend.validation import MASKED_SECRET_VALUE

if TYPE_CHECKING:
    from posthog.models import Team

logger = structlog.get_logger(__name__)

SECRET_ORIGIN_BINDING_FLAG = "cdp-secret-origin-binding"
SECRET_ORIGIN_BINDING_VARIANTS = frozenset({"shadow", "enforce"})


def secret_fingerprint(team_id: int, value: str, key: str) -> str:
    return hmac.new(key.encode(), f"{team_id}:{value}".encode(), hashlib.sha256).hexdigest()


def config_version(kind: str, object_id: object, version: int) -> str:
    """Names one saved config across every function and workflow, because a binding row is shared by
    every holder of the same value, and a bare version number repeats across them."""
    return f"{kind}:{object_id}:{version}"


def binds_secret_origins(team: "Team") -> bool:
    # A failed flag read writes nothing, and a secret with no binding is refused once enforced.
    try:
        variant = posthoganalytics.get_feature_flag(
            SECRET_ORIGIN_BINDING_FLAG,
            str(team.uuid),
            groups={"organization": str(team.organization_id), "project": str(team.id)},
            group_properties={
                "organization": {"id": str(team.organization_id)},
                "project": {"id": str(team.id), "uuid": str(team.uuid)},
            },
            send_feature_flag_events=False,
        )
    except Exception:
        logger.warning("cdp.secret_origin_binding_flag_check_failed", team_id=team.id, exc_info=True)
        return False
    return variant in SECRET_ORIGIN_BINDING_VARIANTS


def typed_secret_values(submitted_inputs: Any, stored_secret_inputs: Any) -> Iterator[str]:
    """Each secret value the request typed and the save stored unchanged.

    `stored_secret_inputs` is the saved encrypted map, so its keys are exactly the secret inputs. A
    dictionary secret yields one value per entry the request typed, and skips the entries it masked.
    """
    if not isinstance(submitted_inputs, dict) or not isinstance(stored_secret_inputs, dict):
        return
    for key, stored in stored_secret_inputs.items():
        submitted = submitted_inputs.get(key)
        if not isinstance(submitted, dict) or not isinstance(stored, dict):
            continue
        submitted_value, stored_value = submitted.get("value"), stored.get("value")
        if isinstance(submitted_value, dict) and isinstance(stored_value, dict):
            pairs = [(entry, stored_value.get(name)) for name, entry in submitted_value.items()]
        else:
            pairs = [(submitted_value, stored_value)]
        for typed, saved in pairs:
            if isinstance(typed, str) and typed and typed != MASKED_SECRET_VALUE and typed == saved:
                yield typed


def authorize_typed_secrets(team_id: int, values: Iterable[str], learn_version: str) -> None:
    """Reset the binding of each typed value to no origins, learning only from `learn_version`.

    Call it in the transaction of the save that creates `learn_version`, so a worker never sees the
    new config with the old binding.
    """
    unique_values = set(values)
    if not unique_values:
        return
    keys = settings.CDP_SECRET_FINGERPRINT_KEYS
    if not keys:
        # Without a key no binding can be written, and the plugin server refuses an unbound secret.
        logger.error("cdp.secret_fingerprint_keys_unset", team_id=team_id)
        return
    primary, *retired = keys
    now = timezone.now()
    with team_scope(team_id):
        if retired:
            # A row under a retired key would still hold origins the reset is meant to drop.
            SecretOriginBinding.objects.filter(
                fingerprint__in=[secret_fingerprint(team_id, value, key) for value in unique_values for key in retired]
            ).delete()
        SecretOriginBinding.objects.bulk_create(
            [
                SecretOriginBinding(
                    team_id=team_id,
                    fingerprint=secret_fingerprint(team_id, value, primary),
                    origins=[],
                    learn_version=learn_version,
                    created_at=now,
                    updated_at=now,
                )
                # Sorted, so two saves that share values lock the rows in the same order and never deadlock.
                for value in sorted(unique_values)
            ],
            update_conflicts=True,
            unique_fields=["team", "fingerprint"],
            update_fields=["origins", "learn_version", "updated_at"],
        )
