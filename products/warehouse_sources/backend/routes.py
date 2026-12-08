from django.conf import settings

from posthog.api.routing import RouterRegistry

from products.warehouse_sources.backend.presentation.views import (
    column_statistics,
    external_data_destination,
    external_data_schema,
    warehouse_alert_destinations,
    warehouse_migration,
)
from products.warehouse_sources.backend.presentation.views.external_data_source.viewset import ExternalDataSourceViewSet


def register_routes(routers: RouterRegistry) -> None:
    # No worker runs an import while sources are off, so the API is absent, not half working.
    if not settings.WAREHOUSE_SOURCES_ENABLED:
        return

    routers.projects.register(
        r"external_data_sources",
        ExternalDataSourceViewSet,
        "project_external_data_sources",
        ["team_id"],
    )
    routers.projects.register(
        r"external_data_destinations",
        external_data_destination.ExternalDataDestinationViewSet,
        "project_external_data_destinations",
        ["team_id"],
    )
    routers.projects.register(
        r"external_data_schemas",
        external_data_schema.ExternalDataSchemaViewset,
        "project_external_data_schemas",
        ["team_id"],
    )
    routers.projects.register(
        r"warehouse_alerts",
        warehouse_alert_destinations.WarehouseAlertDestinationViewSet,
        "project_warehouse_alerts",
        ["team_id"],
    )
    routers.projects.register(
        r"warehouse_column_statistics",
        column_statistics.WarehouseColumnStatisticsViewSet,
        "project_warehouse_column_statistics",
        ["team_id"],
    )
    routers.projects.register(
        r"warehouse_migrations",
        warehouse_migration.WarehouseMigrationViewSet,
        "project_warehouse_migrations",
        ["team_id"],
    )
