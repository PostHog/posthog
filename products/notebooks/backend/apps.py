from django.apps import AppConfig


class NotebooksConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "products.notebooks.backend"
    label = "notebooks"

    def ready(self) -> None:
        from posthog.api.file_system.deletion import (
            register_file_system_type,
            register_post_delete_hook,
            register_post_restore_hook,
            register_pre_restore_hook,
        )
        from posthog.helpers.impersonation import is_impersonated
        from posthog.models.activity_logging.activity_log import Change
        from posthog.models.user import User

        # Lives in its own module: the API module's imports reach the kernel runtime and the
        # tasks sandbox (modal SDK), which must stay off the django.setup() path.
        from products.notebooks.backend.activity_logging import log_notebook_activity

        register_file_system_type(
            "notebook",
            "notebooks",
            "Notebook",
            lookup_field="short_id",
            undo_message="Send PATCH /api/projects/@current/notebooks/{id} with deleted=false.",
        )

        def _post_delete(context, notebook):
            organization = context.organization
            if not organization:
                return
            team = context.team
            team_id = getattr(team, "id", None) if team is not None else None
            if not isinstance(team_id, int):
                return
            user = context.user
            if not isinstance(user, User):
                return
            log_notebook_activity(
                activity="deleted",
                notebook=notebook,
                organization_id=organization.id,
                team_id=team_id,
                user=user,
                was_impersonated=is_impersonated(context.request),
            )

        def _post_restore(context, notebook):
            organization = context.organization
            if not organization:
                return
            team = context.team
            team_id = getattr(team, "id", None) if team is not None else None
            if not isinstance(team_id, int):
                return
            user = context.user
            if not isinstance(user, User):
                return
            log_notebook_activity(
                activity="restored",
                notebook=notebook,
                organization_id=organization.id,
                team_id=team_id,
                user=user,
                was_impersonated=is_impersonated(context.request),
                changes=[Change(type="Notebook", action="changed", field="deleted", before=True, after=False)],
            )

        def _pre_restore(context, notebook):
            from rest_framework.exceptions import ValidationError

            # Imported when the hook runs, so django.setup() does not load the sharing gate and the
            # API modules it imports.
            from posthog.api.sharing_publish_gate import notebook_restore_access_error

            # Only internal callers restore without a user, and access is checked per user.
            if context.user is None:
                return
            if message := notebook_restore_access_error(context.user, notebook, notebook.content):
                raise ValidationError(detail=message)

        register_post_delete_hook("notebook", _post_delete)
        register_pre_restore_hook("notebook", _pre_restore)
        register_post_restore_hook("notebook", _post_restore)
