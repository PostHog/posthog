"""Django app configuration for today."""

from django.apps import AppConfig


class TodayConfig(AppConfig):
    name = "products.today.backend"
    label = "today"

    def ready(self) -> None:
        from products.today.backend import signals  # noqa: F401, PLC0415
