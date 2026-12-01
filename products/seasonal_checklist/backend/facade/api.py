from posthog.models import Team, User

from products.error_tracking.backend.facade.alerts import list_alerts, native_alerts_enabled
from products.error_tracking.backend.facade.api import issue_exists
from products.experiments.backend.facade.api import list_own_running_experiments
from products.feature_flags.backend.facade.flags import has_active_flags

ISSUE_CREATED = "issue_created"


def uses_error_tracking(team: Team, user: User) -> bool:
    return issue_exists(team.id)


def has_new_issue_alert(team: Team, user: User) -> bool:
    alerts = list_alerts(team.id)
    return any(alert.enabled and ISSUE_CREATED in alert.triggers for alert in alerts) and native_alerts_enabled(team.id)


def has_running_experiment(team: Team, user: User) -> bool:
    return bool(list_own_running_experiments(team_id=team.id, user_id=user.id, limit=1))


def uses_feature_flags(team: Team, user: User) -> bool:
    return has_active_flags(team)
