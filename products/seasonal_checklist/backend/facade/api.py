from posthog.models import Team, User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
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
    allowed = authorization.list_objects(
        resource=Resource(type=ResourceType.FEATURE_FLAG, project_id=team.parent_team_id or team.pk),
        action=Action.VIEW,
        subject=Subject(user_id=user.pk),
    )
    sees_every_flag = allowed.complete and allowed.excluded and not allowed.ids
    return sees_every_flag and has_active_flags(team)
