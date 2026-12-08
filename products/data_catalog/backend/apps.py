"""Django app configuration for data_catalog."""

from django.apps import AppConfig


class DataCatalogConfig(AppConfig):
    name = "products.data_catalog.backend"
    label = "data_catalog"
    verbose_name = "Data catalog"

    def ready(self) -> None:
        # noqa: PLC0415 — deferred to app-ready time so importing the signal receiver (which imports
        # models) doesn't run during django.setup().
        from products.data_modeling.backend.facade.deletion_signals import connect_saved_query_deleted  # noqa: PLC0415

        from . import activity_logging  # noqa: F401, PLC0415
        from .logic.relationships import delete_proposals_on_deleted_view  # noqa: PLC0415

        connect_saved_query_deleted(delete_proposals_on_deleted_view, dispatch_uid="data_catalog.delete_proposals")
