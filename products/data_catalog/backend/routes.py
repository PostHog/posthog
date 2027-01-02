from posthog.api.routing import RouterRegistry

from products.data_catalog.backend.presentation.views import (
    CatalogAttentionViewSet,
    CatalogViewSet,
    CertificationViewSet,
    MetricSuggestionViewSet,
    MetricViewSet,
    RelationshipProposalViewSet,
    UsageSnapshotViewSet,
)


def register_routes(routers: RouterRegistry) -> None:
    routers.projects.register(r"data_catalog/metrics", MetricViewSet, "environment_data_catalog_metrics", ["team_id"])
    routers.projects.register(
        r"data_catalog/certifications",
        CertificationViewSet,
        "environment_data_catalog_certifications",
        ["team_id"],
    )
    routers.projects.register(
        r"data_catalog/relationship_proposals",
        RelationshipProposalViewSet,
        "environment_data_catalog_relationship_proposals",
        ["team_id"],
    )
    routers.projects.register(
        r"data_catalog/usage",
        UsageSnapshotViewSet,
        "environment_data_catalog_usage",
        ["team_id"],
    )
    routers.projects.register(
        r"data_catalog/metric_suggestions",
        MetricSuggestionViewSet,
        "project_data_catalog_metric_suggestions",
        ["team_id"],
    )
    routers.projects.register(r"data_catalog", CatalogViewSet, "environment_data_catalog", ["team_id"])
    routers.projects.register(
        r"data_catalog", CatalogAttentionViewSet, "environment_data_catalog_attention", ["team_id"]
    )
