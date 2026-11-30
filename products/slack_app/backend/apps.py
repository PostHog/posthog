from django.apps import AppConfig


class SlackAppConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "products.slack_app.backend"
    label = "slack_app"

    def ready(self) -> None:
        # Import to register Django signal receivers (e.g. cache invalidation on Integration changes)
        from posthog.slack.context_channels import register_context_channel_provider

        import products.slack_app.backend.signals  # noqa: F401
        from products.slack_app.backend import task_profiles
        from products.slack_app.backend.logic import channel_context_enrollment
        from products.slack_app.backend.logic.channel_context_sync import sync_context_channels

        task_profiles.register()
        channel_context_enrollment.connect()
        register_context_channel_provider(sync_context_channels)
