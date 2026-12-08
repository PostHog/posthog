from django.db.models import QuerySet, TextField
from django.db.models.functions import Cast

from posthog.permissions import filter_visible_project_objects

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.feature_flags.backend.models.feature_flag import FeatureFlag


def flag_activity_restricted(*, team_id: int, user_id: int) -> bool:
    resource = Resource(type=ResourceType.FEATURE_FLAG, project_id=team_id)
    # QUERY keeps every flag for an org admin, as the flag list does.
    return authorization.list_objects(
        resource=resource, action=Action.QUERY, subject=Subject(user_id=user_id)
    ).restricts


def readable_flag_item_ids(*, team_id: int, user_id: int) -> QuerySet | None:
    """The activity item ids of the flags this user may read, or None when the user may read every flag's activity.

    A hard-deleted flag keeps its access rules, but the list filter has no row left to apply them to.
    Only a user whom no flag access rule restricts sees the entries of a hard-deleted flag.
    A creator does not count, because the creator exemption needs the flag's row.
    """
    resource = Resource(type=ResourceType.FEATURE_FLAG, project_id=team_id)
    subject = Subject(user_id=user_id)
    # QUERY keeps every flag for an org admin, as the flag list does.
    visible = authorization.list_objects(resource=resource, action=Action.QUERY, subject=subject)
    if not visible.restricts:
        return None
    flags = FeatureFlag.objects_including_soft_deleted.filter(team__project_id=team_id)
    # The flag list admits a user with access to flags or with a grant on at least one flag.
    # It refuses anyone else before it applies the creator exemption.
    has_flag_grant = not visible.excluded and bool(visible.ids)
    if has_flag_grant or authorization.check(resource=resource, action=Action.VIEW, subject=subject):
        flags = filter_visible_project_objects(flags, team_id=team_id, include_all_if_admin=True, user_id=user_id)
    else:
        flags = flags.none()
    return flags.annotate(item_id=Cast("id", output_field=TextField())).values("item_id")
