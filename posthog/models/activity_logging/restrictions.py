from django.db.models import Q, QuerySet

from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.user import User


def exclude_loop_activity(queryset: QuerySet[ActivityLog]) -> QuerySet[ActivityLog]:
    # Legacy loop rows can hold another member's personal loop config, and the loops that decided
    # who may see them are gone, so no one sees them.
    return queryset.exclude(scope="Loop")


def restrict_canvas_activity(queryset: QuerySet[ActivityLog], team_id: int, user) -> QuerySet[ActivityLog]:
    """Keep Canvas metadata hidden by channel visibility or source policy out of the feed.

    Restrict `Canvas`-scoped rows to canvases this user may access through `CanvasViewSet`.
    Lazy import keeps the canvas product off this module's path.
    """
    from products.canvas.backend.facade import access as canvas_activity  # noqa: PLC0415

    visible_ids = canvas_activity.visible_canvas_ids(team_id, getattr(user, "id", None))
    return queryset.exclude(Q(scope="Canvas") & ~Q(item_id__in=visible_ids))


def restrict_dashboard_v2_activity(queryset: QuerySet[ActivityLog], team_id: int, user) -> QuerySet[ActivityLog]:
    """Hide activity of v2 boards that the viewer's `dashboard` object rules keep them from opening.

    Lazy imports keep the dashboards and authorization products off this module's path.
    """
    from products.authorization.backend.facade import api as authorization_api  # noqa: PLC0415
    from products.authorization.backend.facade.contracts import Resource, Subject  # noqa: PLC0415
    from products.authorization.backend.facade.enums import Action, ResourceType  # noqa: PLC0415
    from products.dashboards.backend.facade import api as dashboards_api  # noqa: PLC0415
    from products.dashboards.backend.facade.contracts import BoardListAccess  # noqa: PLC0415

    # QUERY keeps every board for an org admin, as the board list does.
    visible = authorization_api.list_objects(
        resource=Resource(type=ResourceType.DASHBOARD, project_id=team_id),
        action=Action.QUERY,
        subject=Subject(user_id=user.id),
    )
    if visible.excluded and not visible.ids:
        return queryset
    # A capped list is neither excluded nor holds ids, so it hides every board but the viewer's own.
    hidden_ids = dashboards_api.hidden_board_ids(
        team_id,
        BoardListAccess(
            viewer_id=user.id,
            only_allowed=not visible.excluded,
            allowed_ids=frozenset() if visible.excluded else visible.ids,
            blocked_ids=visible.ids if visible.excluded else frozenset(),
        ),
    )
    if not hidden_ids:
        return queryset
    return queryset.exclude(Q(scope="Dashboard") & Q(detail__type="dashboard_v2") & Q(item_id__in=hidden_ids))


def restrict_feature_flag_activity(
    queryset: QuerySet[ActivityLog], team_id: int, user_id: int
) -> QuerySet[ActivityLog]:
    """Hide activity of flags that the viewer's `feature_flag` object rules keep out of their flag list.

    A lazy import keeps the feature flags product off this module's path.
    """
    from products.feature_flags.backend.facade import api as feature_flags_api  # noqa: PLC0415

    unreadable = feature_flags_api.unreadable_flag_activity(team_id=team_id, user_id=user_id)
    return queryset if unreadable is None else queryset.exclude(unreadable)


def restrict_project_activity(queryset: QuerySet[ActivityLog], team_id: int, user: User) -> QuerySet[ActivityLog]:
    """Hide the rows of objects that a project feed's viewer may not see, for every scope with per-object rules."""
    queryset = exclude_loop_activity(queryset)
    queryset = restrict_canvas_activity(queryset, team_id, user)
    queryset = restrict_dashboard_v2_activity(queryset, team_id, user)
    return restrict_feature_flag_activity(queryset, team_id, user.id)


def restrict_canvas_activity_for_org(queryset: QuerySet[ActivityLog], organization_id, user) -> QuerySet[ActivityLog]:
    """Org-wide equivalent of `restrict_canvas_activity`. The org route has no single
    `team_id`, so deny canvases hidden by channel visibility or source policy across the
    org. Canvases are soft-deleted, so their visibility stays computable without a snapshot.
    """
    from products.canvas.backend.facade import access as canvas_activity  # noqa: PLC0415

    hidden_ids = canvas_activity.hidden_canvas_ids_for_org(organization_id, getattr(user, "id", None))
    if not hidden_ids:
        return queryset
    return queryset.exclude(Q(scope="Canvas") & Q(item_id__in=hidden_ids))
