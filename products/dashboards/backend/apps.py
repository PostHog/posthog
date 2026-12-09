"""Django app configuration for dashboards."""

from django.apps import AppConfig


class DashboardsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "products.dashboards.backend"
    label = "dashboards"

    def ready(self) -> None:
        # Connect the dashboard/dashboard-widget activity-log receivers at app-population. They used
        # to wire in as an import side effect of the viewset module; the lazy API router no longer
        # pulls that, so a process that never builds the router (celery, temporal, migrate) would
        # drop audit logs on dashboard writes. They live in a light activity_logging module because
        # the dashboard viewset pulls scipy via the error-tracking widget query runners.
        from posthog.models.file_system.unfiled_file_saver import register_mixin_model  # noqa: PLC0415
        from posthog.models.resource_transfer.registered_models import register_model  # noqa: PLC0415

        from products.dashboards.backend import activity_logging  # noqa: F401, PLC0415
        from products.dashboards.backend.models import Dashboard, DashboardTile, DashboardWidget, Text  # noqa: PLC0415

        # Core keeps per-model registries for unfiled items and resource transfer. Registering from
        # here lets those modules look the classes up instead of importing this product's models.
        register_mixin_model("dashboard", Dashboard)
        register_model("Dashboard", Dashboard)
        register_model("DashboardTile", DashboardTile)
        register_model("DashboardWidget", DashboardWidget)
        register_model("Text", Text)

        from products.access_control.backend.facade.object_names import (  # noqa: PLC0415
            register_object_visibility_filter,
        )

        # A board title is as private as the board, so access settings and rule audit entries must not name one
        # for a member who cannot open it.
        def _access_rule_target_ids(team_id: int, user_id: int | None, sandboxed: bool) -> list[str]:
            from posthog.models import Team, User  # noqa: PLC0415

            from products.access_control.backend.facade.user_access_control import UserAccessControl  # noqa: PLC0415
            from products.dashboards.backend.facade.contracts import BoardListAccess  # noqa: PLC0415
            from products.dashboards.backend.v2.boards import visible_board_ids  # noqa: PLC0415

            if user_id is None:
                return []
            user_access_control = UserAccessControl(
                user=User.objects.get(pk=user_id), team=Team.objects.get(pk=team_id)
            )
            access = user_access_control.list_access_filter("dashboard_v2_board", include_all_if_admin=True)
            return visible_board_ids(
                team_id,
                None
                if access is None
                else BoardListAccess(
                    viewer_id=user_id,
                    only_allowed=access.only_allowed,
                    allowed_ids=access.allowed_ids,
                    blocked_ids=access.blocked_ids,
                ),
            )

        register_object_visibility_filter("dashboard_v2_board", _access_rule_target_ids)
