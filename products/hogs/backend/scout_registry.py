from django.utils import timezone

from products.hogs.backend.models import Topic
from products.signals.backend.facade import api as signals
from products.signals.backend.facade.taxonomy import SignalSourceProduct

SOURCE = SignalSourceProduct.HOGS.value


def scout_team_id(topic: Topic) -> int:
    return topic.team.parent_team_id or topic.team_id


def is_goal_scout(skill_name: str) -> bool:
    return skill_name.startswith("scout-hogs-goal-")


def owned_scouts(topic: Topic) -> list[signals.SourceScout]:
    return signals.scouts_for_source(scout_team_id(topic), SOURCE, str(topic.pk))


def register_scout(topic: Topic, scout: signals.SourceScout) -> bool:
    registry = topic.state.setdefault("scout_registry", {})
    old = registry.get(scout.skill_name)
    if old and old["config_id"] == scout.config_id and old["deleted_at"] is None:
        return False
    registry[scout.skill_name] = {
        "config_id": scout.config_id,
        "created_at": old["created_at"] if old else scout.created_at.isoformat(),
        "deleted_at": None,
        "budget_paused": None,
    }
    return True


def sync_registry(topic: Topic, scouts: list[signals.SourceScout]) -> bool:
    changed = False
    for scout in scouts:
        if register_scout(topic, scout):
            changed = True
    live = {scout.skill_name for scout in scouts}
    for name, row in topic.state.get("scout_registry", {}).items():
        if name not in live and row["deleted_at"] is None:
            row.update(deleted_at=timezone.now().isoformat(), budget_paused=None)
            changed = True
    return changed
