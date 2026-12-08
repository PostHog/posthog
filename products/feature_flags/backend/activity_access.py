from django.db.models import QuerySet, TextField
from django.db.models.functions import Cast

from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.permissions import filter_visible_project_objects

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import ObjectIds, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.feature_flags.backend.models.feature_flag import FeatureFlag


def _visible_flags(*, team_id: int, user_id: int) -> ObjectIds:
    # QUERY keeps every flag for an org admin, as the flag list does.
    return authorization.list_objects(
        resource=Resource(type=ResourceType.FEATURE_FLAG, project_id=team_id),
        action=Action.QUERY,
        subject=Subject(user_id=user_id),
    )


def flag_activity_restricted(*, team_id: int, user_id: int) -> bool:
    return _visible_flags(team_id=team_id, user_id=user_id).restricts


def readable_flag_item_ids(*, team_id: int, user_id: int) -> QuerySet | None:
    """The activity item ids of the flags this user may read, or None when the user may read every flag's activity.

    A hard-deleted flag keeps its access rules, but the list filter has no row left to apply them to.
    Only a user whom no flag access rule restricts sees the entries of a hard-deleted flag.
    A creator does not count, because the creator exemption needs the flag's row.
    """
    if not _visible_flags(team_id=team_id, user_id=user_id).restricts:
        return None
    flags = FeatureFlag.objects_including_soft_deleted.filter(team__project_id=team_id)
    # The flag list admits a user with resource access or with a viewer grant on at least one flag, from any
    # role or member rule. It refuses anyone else before it applies the creator exemption.
    resource = Resource(type=ResourceType.FEATURE_FLAG, project_id=team_id)
    subject = Subject(user_id=user_id)
    team = Team.objects.filter(pk=team_id).first()
    user = User.objects.filter(pk=user_id).first()
    if (
        team is not None
        and user is not None
        and (
            authorization.check(resource=resource, action=Action.VIEW, subject=subject)
            or UserAccessControl(user=user, team=team).has_any_specific_access_for_resource("feature_flag", "viewer")
        )
    ):
        flags = filter_visible_project_objects(flags, team_id=team_id, include_all_if_admin=True, user_id=user_id)
    else:
        flags = flags.none()
    return flags.annotate(item_id=Cast("id", output_field=TextField())).values("item_id")
