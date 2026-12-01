from collections.abc import Callable

from posthog.models import Team, User

from .alerts import has_issue_created_alert
from .api import issue_exists


def has_issues(team: Team, user: User) -> bool:
    return issue_exists(team.id)


def has_new_issue_alert(team: Team, user: User) -> bool:
    return has_issue_created_alert(team.id)


SEASONAL_FACTS: dict[str, Callable[[Team, User], bool]] = {
    "error_tracking.has_issues": has_issues,
    "error_tracking.has_new_issue_alert": has_new_issue_alert,
}
