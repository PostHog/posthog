from django.db.models import Q, QuerySet, TextField
from django.db.models.functions import Cast

from posthog.permissions import filter_visible_project_objects

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.feature_flags.backend.models.feature_flag import FeatureFlag


def readable_flag_item_ids(*, team_id: int, user_id: int) -> QuerySet | None:
    """The activity item ids of the flags this user may read, or None when the user may read every flag's activity.

    A hard-deleted flag keeps its access rules, but the list filter has no row left to apply them to.
    Only a user whom no flag access rule restricts sees the entries of a hard-deleted flag.
    A creator does not count, because the creator exemption needs the flag's row.
    """
    # QUERY keeps every flag for an org admin, as the flag list does.
    visible = authorization.list_objects(
        resource=Resource(type=ResourceType.FEATURE_FLAG, project_id=team_id),
        action=Action.QUERY,
        subject=Subject(user_id=user_id),
    )
    if not visible.restricts:
        return None
    return (
        filter_visible_project_objects(
            FeatureFlag.objects_including_soft_deleted.filter(team__project_id=team_id),
            team_id=team_id,
            include_all_if_admin=True,
            user_id=user_id,
        )
        .annotate(item_id=Cast("id", output_field=TextField()))
        .values("item_id")
    )


def unreadable_flag_activity(*, team_id: int, user_id: int) -> Q | None:
    readable = readable_flag_item_ids(team_id=team_id, user_id=user_id)
    if readable is None:
        return None
    return Q(scope="FeatureFlag") & ~Q(item_id__in=readable)
