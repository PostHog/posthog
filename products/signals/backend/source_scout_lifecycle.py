import uuid
import hashlib
from importlib import import_module
from typing import TYPE_CHECKING, Any, cast

from django.db import transaction
from django.utils import timezone

from rest_framework.request import Request

from posthog.models import Team, User

from products.signals.backend.facade.source_scouts import (
    SOURCE_TEMPLATE_HASH_METADATA_KEY,
    SOURCE_TEMPLATE_METADATA_KEY,
)
from products.signals.backend.models import SignalScoutConfig

if TYPE_CHECKING:
    from products.signals.backend.facade.api import ScoutLifecycleRequest


@transaction.atomic
def set_source_scout_enabled(
    *,
    team: Team,
    user: User,
    source_product: str,
    source_id: str,
    config_id: uuid.UUID,
    enabled: bool,
    request: "ScoutLifecycleRequest",
) -> SignalScoutConfig | None:
    request = cast(Request, request)
    from posthog.permissions import get_authenticator_scopes  # noqa: PLC0415

    from products.signals.backend.scout_harness.team_limits import max_enabled_scouts_for_team  # noqa: PLC0415
    from products.signals.backend.scout_harness.views import (  # noqa: PLC0415
        _upsert_scout_config,
        guard_scout_lifecycle_fields,
    )
    from products.signals.backend.trial.service import TrialService  # noqa: PLC0415

    config = (
        SignalScoutConfig.objects.for_team(team.id)
        .select_for_update()
        .filter(id=config_id, source_product=source_product, source_id=source_id)
        .first()
    )
    if config is None:
        return None
    if config.enabled != enabled:
        changes = {"enabled": enabled}
        guard_scout_lifecycle_fields(
            request=request,
            team=team,
            skill_name=config.skill_name,
            config=config,
            requested=changes,
            action="partial_update",
        )
        with TrialService(team).enroll_on_activation(
            user=user, api_scopes=get_authenticator_scopes(request.successful_authenticator), enabled=enabled
        ):
            config, _ = _upsert_scout_config(
                team_id=team.id,
                skill_name=config.skill_name,
                tunables=changes,
                request=request,
                max_enabled_scouts=max_enabled_scouts_for_team(team.id),
                serializer_context={"team": team, "project_id": team.project_id, "request": request},
            )
    return config


def publish_source_scout_body(
    *,
    team_id: int,
    skill_name: str,
    base_version: int,
    body: str,
    template: str,
    source_product: str | None = None,
    source_id: str | None = None,
    structured_output_schema: dict[str, Any] | None = None,
) -> bool:
    service = import_module("products.skills.backend.api.skill_services")

    if structured_output_schema is not None:
        if not source_product or not source_id:
            return False
        import_module(
            "products.signals.backend.scout_harness.tools.structured_output"
        ).validate_structured_output_schema(structured_output_schema)
    try:
        with transaction.atomic():
            service.publish_skill_version(
                Team.objects.get(pk=team_id),
                user=None,
                skill_name=skill_name,
                body=body,
                base_version=base_version,
                version_description="Updated to the latest template",
                system_metadata={
                    SOURCE_TEMPLATE_METADATA_KEY: template,
                    SOURCE_TEMPLATE_HASH_METADATA_KEY: hashlib.sha256(body.encode("utf-8")).hexdigest(),
                },
            )
            if structured_output_schema is not None and not SignalScoutConfig.objects.for_team(team_id).filter(
                skill_name=skill_name, source_product=source_product, source_id=source_id
            ).update(structured_output_schema=structured_output_schema, updated_at=timezone.now()):
                transaction.set_rollback(True)
                return False
    except (service.LLMSkillNotFoundError, service.LLMSkillVersionConflictError):
        return False
    return True
