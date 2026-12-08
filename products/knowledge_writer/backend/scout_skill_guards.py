from typing import TYPE_CHECKING

from django.utils.module_loading import import_string

from posthog.models.team import Team
from posthog.models.user import User

from products.skills.backend.api.archive_guards import SkillArchiveRefused, SkillPublishRefused, SkillRenameRefused

from .adapters.docs_feedback import SCOUT_NAME
from .settings import configured_writer_team_id

if TYPE_CHECKING:
    from products.skills.backend.models.skills import LLMSkill

IS_SCOUT_PROVISIONED_PATH = "products.knowledge_writer.backend.logic.docs_feedback_scout.is_scout_provisioned"
SCOUT_SKILL_LOCKED_MESSAGE = (
    "Knowledge Writer runs this skill, so only its code can change it. "
    "Change SCOUT_BODY in products/knowledge_writer and run knowledge_writer_docs_feedback_scout."
)


def is_writer_team(team: Team) -> bool:
    writer_team_id = configured_writer_team_id()
    return writer_team_id is not None and writer_team_id in (team.id, team.parent_team_id)


def is_writer_scout_skill(team: Team, skill_name: str) -> bool:
    if skill_name != SCOUT_NAME or not is_writer_team(team):
        return False
    return import_string(IS_SCOUT_PROVISIONED_PATH)(team.id)


def refuse_scout_skill_edit(team: Team, skill: "LLMSkill", user: User) -> None:
    if is_writer_scout_skill(team, skill.name):
        raise SkillPublishRefused(SCOUT_SKILL_LOCKED_MESSAGE)


def refuse_scout_skill_archive(team: Team, skill_name: str, user: User, authenticator: object) -> None:
    if is_writer_scout_skill(team, skill_name):
        raise SkillArchiveRefused(SCOUT_SKILL_LOCKED_MESSAGE)


def refuse_scout_skill_rename(
    team: Team, skill_name: str, new_name: str, user: User | None, authenticator: object
) -> None:
    if user is not None and is_writer_scout_skill(team, skill_name):
        raise SkillRenameRefused(SCOUT_SKILL_LOCKED_MESSAGE)
