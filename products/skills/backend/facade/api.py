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


@frozen
class ReadableSkill:
    name: str
    description: str
    body: str
    version: int


def readable_skills(*, team_id: int, user_id: int, names: Iterable[str]) -> list[ReadableSkill]:
    """The live skills named in `names` that the user may view, by name."""
    team = Team.objects.get(pk=team_id)
    rows = (
        readable_live_skills(team, user_id)
        .filter(name__in=list(names))
        .order_by("name")
        .values_list("name", "description", "body", "version")
    )
    return [
        ReadableSkill(name=name, description=description, body=body, version=version)
        for name, description, body, version in rows
    ]
