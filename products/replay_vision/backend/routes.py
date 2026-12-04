from posthog.api.routing import RouterRegistry

from products.replay_vision.backend.api import (
    ObservationRequestViewSet,
    ReplayObservationViewSet,
    ReplayScannerBackfillViewSet,
    ReplayScannerBreakdownViewSet,
    ReplayScannerVariantsViewSet,
    ReplayScannerViewSet,
    ScannerScoutReportViewSet,
    ScannerScoutViewSet,
    SessionReplayObservationViewSet,
    VisionAlertViewSet,
    VisionGroupViewSet,
    VisionQuotaViewSet,
    VisionThemeViewSet,
)


def register_routes(routers: RouterRegistry) -> None:
    project_vision_scanners_router = routers.projects.register(
        r"vision/scanners", ReplayScannerViewSet, "project_vision_scanners", ["team_id"]
    )
    project_vision_scanners_router.register(
        r"scouts",
        ScannerScoutViewSet,
        "project_vision_scanner_scouts",
        ["team_id", "scanner_id"],
    )
    project_vision_scanners_router.register(
        r"scout_reports",
        ScannerScoutReportViewSet,
        "project_vision_scanner_scout_reports",
        ["team_id", "scanner_id"],
    )
    project_vision_scanners_router.register(
        r"observations", ReplayObservationViewSet, "project_vision_scanner_observations", ["team_id", "scanner_id"]
    )
    project_vision_scanners_router.register(
        r"backfills", ReplayScannerBackfillViewSet, "project_vision_scanner_backfills", ["team_id", "scanner_id"]
    )
    project_vision_scanners_router.register(
        r"variants", ReplayScannerVariantsViewSet, "project_vision_scanner_variants", ["team_id", "scanner_id"]
    )
    project_vision_scanners_router.register(
        r"breakdown", ReplayScannerBreakdownViewSet, "project_vision_scanner_breakdown", ["team_id", "scanner_id"]
    )
    routers.projects.register(
        r"vision/observations", SessionReplayObservationViewSet, "project_vision_observations", ["team_id"]
    )
    routers.projects.register(
        r"vision/requests", ObservationRequestViewSet, "project_vision_observation_requests", ["team_id"]
    )
    routers.projects.register(r"vision/quota", VisionQuotaViewSet, "project_vision_quota", ["team_id"])
    routers.projects.register(r"vision/alerts", VisionAlertViewSet, "project_vision_alerts", ["team_id"])
    routers.projects.register(r"vision/themes", VisionThemeViewSet, "project_vision_themes", ["team_id"])
    routers.projects.register(r"vision/groups", VisionGroupViewSet, "project_vision_groups", ["team_id"])
