from products.signals.backend.facade import api as signals_facade

from ..adapters.docs_feedback import SCOUT_BODY, SCOUT_NAME, SCOUT_SOURCE_ID, SCOUT_TEMPLATE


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
