from products.hogs.backend.models import Topic
from products.hogs.backend.scout_registry import scout_team_id
from products.signals.backend.facade.reports import user_may_receive_report_push


def may_read_report(topic: Topic, report_id: str | None, include_scouts: bool) -> bool:
    return bool(
        include_scouts
        and report_id
        and user_may_receive_report_push(user=topic.owner, team_id=scout_team_id(topic), report_id=report_id)
    )
