from posthog.api.routing import RouterRegistry

from products.growth.backend.api.ai_enrichment import AIEnrichmentViewSet
from products.growth.backend.api.identity_matching import IdentityMatchingLinkViewSet
from products.growth.backend.api.product_push import ProductPushCampaignViewSet
from products.growth.backend.presentation.views.rescore import GrowthEnrichmentViewSet
from products.growth.backend.presentation.views.scoring import ScoringViewSet
from products.growth.backend.presentation.views.support_booking_popup import SupportBookingPopupViewSet


def register_routes(routers: RouterRegistry) -> None:
    routers.projects.register(
        r"identity_matching_links", IdentityMatchingLinkViewSet, "project_identity_matching_links", ["team_id"]
    )
    routers.organizations.register(
        r"product_push_campaign",
        ProductPushCampaignViewSet,
        "organization_product_push_campaign",
        ["organization_id"],
    )
    routers.organizations.register(
        r"support_booking_popup", SupportBookingPopupViewSet, "organization_support_booking_popup", ["organization_id"]
    )
    # Staff-only, unscoped: prompt configs are instance-global, not team/org scoped.
    routers.root.register(r"growth_ai_enrichment", AIEnrichmentViewSet, "growth_ai_enrichment")
    routers.root.register(r"growth_enrichment_scoring", ScoringViewSet, "growth_enrichment_scoring")
    # Unauthenticated, unscoped: called by a realtime destination via shared-secret header.
    routers.root.register(r"growth_enrichment", GrowthEnrichmentViewSet, "growth_enrichment")
