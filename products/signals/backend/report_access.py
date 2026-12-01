from posthog.models import Team, User

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.signals.backend.models import SignalReport

INBOX_FILTERABLE_REPORT_STATUSES = frozenset(SignalReport.Status.values) - {SignalReport.Status.DELETED}
DEFAULT_INBOX_REPORT_STATUSES = INBOX_FILTERABLE_REPORT_STATUSES - {SignalReport.Status.SUPPRESSED}


def may_read_reports(*, user: User, team: Team) -> bool:
    return UserAccessControl(user=user, team=team).check_access_level_for_resource("task", "viewer")


def may_write_reports(*, user: User, team: Team) -> bool:
    return UserAccessControl(user=user, team=team).check_access_level_for_resource("task", "editor")
