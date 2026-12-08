"""Global search over a project's canvases: standalone freeform canvases the user may open."""

from typing import Any

from django.db.models import F

from posthog.helpers.full_text_search import build_rank

from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import ResourceType
from products.authorization.backend.presentation.querysets import filter_queryset
from products.canvas.backend.facade.contracts import CanvasSearchHit, CanvasSearchResults, CanvasViewer
from products.canvas.backend.facade.enums import CanvasAccess
from products.canvas.backend.logic.access import authorized_canvases
from products.canvas.backend.models import Canvas

SEARCH_FIELDS: dict[str, Any] = {"name": "A"}
SEARCH_RANK_THRESHOLD = 0.05


def search(
    *, project_id: int, viewer: CanvasViewer, query: str | None, limit: int, include_count: bool
) -> CanvasSearchResults:
    queryset = authorized_canvases(viewer, CanvasAccess.READ).filter(**Canvas.FILED_ANALYSIS_FILTER)
    queryset = filter_queryset(
        queryset,
        resource=Resource(type=ResourceType.CANVAS, project_id=project_id),
        subject=Subject(user_id=viewer.user_id) if viewer.user_id is not None else None,
    )
    if query:
        queryset = queryset.annotate(rank=build_rank(SEARCH_FIELDS, query, config="simple"))
        queryset = queryset.filter(rank__gt=SEARCH_RANK_THRESHOLD).order_by("-rank")
    else:
        queryset = queryset.order_by(F("name").asc(nulls_first=True))
    total_count = queryset.count() if include_count else 0
    fields = ["id", "name", "created_by_id", "rank"] if query else ["id", "name", "created_by_id"]
    hits = [
        CanvasSearchHit(id=row["id"], name=row["name"], created_by_id=row["created_by_id"], rank=row.get("rank"))
        for row in queryset[:limit].values(*fields)
    ]
    return CanvasSearchResults(hits=hits, total_count=total_count)
