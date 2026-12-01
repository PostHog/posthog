"""The public interface of product tours: the functions core and other products call."""

from posthog.models.jsonb_path import jsonb_path_exists
from posthog.resource_references.contracts import EventMatch, ReferencingResource

from products.product_tours.backend.models import ProductTour

# A tour shows on its trigger events, `conditions.events.values[].name`, and a pending tour stops on its cancel events,
# `conditions.cancelEvents.values[].name`. It can also show on its trigger actions, `conditions.actions.values[].id`.
_CONDITIONS_EVENT_JSONPATH = (
    "$.conditions ? (exists(@.events.values[*] ? (@.name == $event))"
    " || exists(@.cancelEvents.values[*] ? (@.name == $event))"
    " || exists(@.actions.values[*] ? (@.id == $action_ids[*] || @.id == $action_id_strs[*])))"
)


def product_tours_referencing_event(*, team_id: int, match: EventMatch, limit: int) -> list[ReferencingResource]:
    """Up to `limit` product tours of the team, not archived, that the event or one of its actions shows or cancels.

    Newest first.
    """
    rows = (
        # The default manager leaves out archived tours.
        ProductTour.objects.filter(team_id=team_id)
        .filter(jsonb_path_exists("content", _CONDITIONS_EVENT_JSONPATH, match.jsonpath_vars()))
        .order_by("-created_at", "id")
        .values("id", "team_id", "name", "created_at", "created_by_id")
    )
    return [
        ReferencingResource(
            id=str(row["id"]),
            url_id=str(row["id"]),
            team_id=row["team_id"],
            name=row["name"],
            created_at=row["created_at"],
            created_by_id=row["created_by_id"],
        )
        for row in rows[:limit]
    ]
