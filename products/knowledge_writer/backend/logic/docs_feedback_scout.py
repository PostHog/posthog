from typing import TYPE_CHECKING

from posthog.models.team import Team
from posthog.models.user import User

from products.signals.backend.facade import api as signals_facade
from products.skills.backend.api.archive_guards import SkillArchiveRefused, SkillPublishRefused, SkillRenameRefused

from ..adapters.docs_feedback import SCOUT_BODY, SCOUT_NAME, SCOUT_SOURCE_ID, SCOUT_TEMPLATE
from ..settings import configured_writer_team_id

if TYPE_CHECKING:
    from products.skills.backend.models.skills import LLMSkill

SCOUT_SKILL_LOCKED_MESSAGE = (
    "Knowledge Writer runs this skill, so only its code can change it. "
    "Change SCOUT_BODY in products/knowledge_writer and run knowledge_writer_docs_feedback_scout."
)


def is_writer_team(team: Team) -> bool:
    writer_team_id = configured_writer_team_id()
    return writer_team_id is not None and writer_team_id in (team.id, team.parent_team_id)


def refuse_scout_skill_edit(team: Team, skill: "LLMSkill", user: User) -> None:
    if skill.name == SCOUT_NAME and is_writer_team(team):
        raise SkillPublishRefused(SCOUT_SKILL_LOCKED_MESSAGE)


def refuse_scout_skill_archive(team: Team, skill_name: str, user: User, authenticator: object) -> None:
    if skill_name == SCOUT_NAME and is_writer_team(team):
        raise SkillArchiveRefused(SCOUT_SKILL_LOCKED_MESSAGE)


def refuse_scout_skill_rename(
    team: Team, skill_name: str, new_name: str, user: User | None, authenticator: object
) -> None:
    if user is None or SCOUT_NAME not in (skill_name, new_name) or not is_writer_team(team):
        return
    raise SkillRenameRefused(SCOUT_SKILL_LOCKED_MESSAGE)


def refresh_scout_skill(team_id: int, skill_name: str, source_id: str) -> None:
    if skill_name != SCOUT_NAME or source_id != SCOUT_SOURCE_ID:
        return
    live_skill = signals_facade.source_scout_skill(team_id, SCOUT_NAME)
    if live_skill is None:
        return
    if live_skill.body != SCOUT_BODY:
        signals_facade.publish_source_scout_body(
            team_id=team_id,
            skill_name=SCOUT_NAME,
            base_version=live_skill.version,
            body=SCOUT_BODY,
            template=SCOUT_TEMPLATE,
        )
        return
    if live_skill.template != SCOUT_TEMPLATE:
        signals_facade.set_source_scout_template(
            team_id=team_id, skill_name=SCOUT_NAME, version=live_skill.version, template=SCOUT_TEMPLATE
        )


def is_scout_skill_reviewed(team_id: int) -> bool:
    live_skill = signals_facade.source_scout_skill(team_id, SCOUT_NAME)
    return live_skill is not None and live_skill.body == SCOUT_BODY and live_skill.template == SCOUT_TEMPLATE
