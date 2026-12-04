from posthog.api.routing import RouterRegistry

from products.hogs.backend.presentation.replica import ReplicaViewSet
from products.hogs.backend.presentation.views import TopicViewSet


def register_routes(routers: RouterRegistry) -> None:
    routers.projects.register(r"hogs/v1", ReplicaViewSet, "project_hogs_replica", ["team_id"])
    routers.projects.register(r"hogs/topics", TopicViewSet, "project_hogs_topics", ["team_id"])
