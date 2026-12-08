from collections.abc import Iterable

from posthog.dataclasses import frozen
from posthog.models import Team

from products.skills.backend.api.skill_services import get_skill_by_name_from_db, readable_live_skills

_MAX_SKILL_PROMPT_BODY_BYTES = 64 * 1024


@frozen
class SkillPrompt:
    body: str
    version: int


def get_skill_prompt_for_audit(*, team_id: int, skill_name: str) -> SkillPrompt | None:
    """Admin-issued audit credentials authorize skill reads independently of user permissions."""
    team = Team.objects.filter(pk=team_id, project__is_pending_deletion=False).first()
    if team is None:
        return None

    skill = get_skill_by_name_from_db(team, skill_name)
    if skill is None or not skill.body or len(skill.body.encode("utf-8")) > _MAX_SKILL_PROMPT_BODY_BYTES:
        return None

    if skill.files.exists():
        return None

    return SkillPrompt(body=skill.body, version=skill.version)


def readable_skill_names(*, team_id: int, user_id: int, names: Iterable[str]) -> set[str]:
    """The names in `names` of live skills in the team that the user may view."""
    team = Team.objects.get(pk=team_id)
    return set(readable_live_skills(team, user_id).filter(name__in=list(names)).values_list("name", flat=True))
