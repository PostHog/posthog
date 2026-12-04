from django.apps import AppConfig


class SlackAppConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "products.slack_app.backend"
    label = "slack_app"

    def ready(self) -> None:
        # Import to register Django signal receivers (e.g. cache invalidation on Integration changes)
        import products.slack_app.backend.signals  # noqa: F401
        from products.slack_app.backend import task_profiles
        from products.slack_app.backend.logic import channel_context_enrollment

        task_profiles.register()
        channel_context_enrollment.connect()
