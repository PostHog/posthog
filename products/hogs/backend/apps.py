from django.apps import AppConfig


class HogsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "products.hogs.backend"
    # Existing installations record this label in django_migrations and use it as their table prefix.
    label = "meep"
    verbose_name = "Hogs"

    def ready(self) -> None:
        from posthog.tasks.periodic import register_periodic_tasks  # noqa: PLC0415

        from products.cdp.backend.facade.workflow_step_results import on_step_succeeded  # noqa: PLC0415
        from products.hogs.backend import task_profiles  # noqa: PLC0415
        from products.hogs.backend.chat import run_saved  # noqa: PLC0415
        from products.hogs.backend.periodic_tasks import register_periodic_tasks as register_hogs_tasks  # noqa: PLC0415
        from products.hogs.backend.routine_results import publish_step_result  # noqa: PLC0415
        from products.tasks.backend.facade.task_run_signals import connect_task_run_post_save  # noqa: PLC0415

        on_step_succeeded(publish_step_result, dispatch_uid="hogs.publish_step_result")
        register_periodic_tasks.connect(register_hogs_tasks, dispatch_uid="hogs.register_periodic_tasks")
        task_profiles.register()
        connect_task_run_post_save(run_saved, dispatch_uid="hogs.run_saved")
