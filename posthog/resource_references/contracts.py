"""Contracts for the resources that use an action or an event.

The action references and the event references endpoints share these, so the two return one shape.
No Django imports: product facades take and return these types.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

from posthog.constants import UserType
from posthog.dataclasses import frozen
from posthog.enums import LabeledStrEnum


class ResourceReferenceType(LabeledStrEnum):
    INSIGHT = "insight", "Insight"
    EXPERIMENT = "experiment", "Experiment"
    SHARED_METRIC = "shared_metric", "Shared metric"
    ACTION = "action", "Action"
    COHORT = "cohort", "Cohort"
    HOG_FUNCTION = "hog_function", "Destination"
    WORKFLOW = "workflow", "Workflow"
    SURVEY = "survey", "Survey"


@frozen
class EventMatch:
    """What a product matches its resources against: an event name, and the actions that fire on it.

    A resource matches when it names the event, or when it names one of the actions. The caller finds
    the actions once, so no product repeats that lookup.
    """

    event: str
    action_ids: tuple[int, ...]

    def jsonpath_vars(self) -> dict[str, Any]:
        """The `$event`, `$action_ids` and `$action_id_strs` variables for a jsonb_path_exists pattern.

        A stored reference can hold an action id as a number or as a string, so the ids come both ways.
        """
        return {
            "event": self.event,
            "action_ids": list(self.action_ids),
            "action_id_strs": [str(action_id) for action_id in self.action_ids],
        }


@frozen
class ReferencingResource:
    """A resource that a product found for an `EventMatch`."""

    # The id access control knows the resource by: an integer or a UUID, depending on the product.
    id: str
    # The id the resource's URL takes. It is `id`, except for an insight, whose URL takes its short id.
    url_id: str
    # The resource's own team, so the caller can check access per environment.
    team_id: int
    name: str | None
    created_at: datetime | None
    created_by_id: int | None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "ReferencingResource":
        """A resource from a `.values(*REFERENCING_RESOURCE_FIELDS)` row, for a resource whose URL takes its own id."""
        return cls(
            id=str(row["id"]),
            url_id=str(row["id"]),
            team_id=row["team_id"],
            name=row["name"],
            created_at=row["created_at"],
            created_by_id=row["created_by_id"],
        )


REFERENCING_RESOURCE_FIELDS = ("id", "team_id", "name", "created_at", "created_by_id")


@frozen
class ResourceCreator:
    """The user fields the API shows for a creator, the ones core's `UserBasicSerializer` renders."""

    type: UserType
    id: int
    uuid: UUID
    distinct_id: str | None
    first_name: str
    last_name: str
    email: str
    is_email_verified: bool | None
    hedgehog_config: dict[str, Any] | None
    role_at_organization: str | None


@frozen
class ResourceReference:
    """A resource of a product that uses an action or an event."""

    type: ResourceReferenceType
    # An integer, a UUID or an insight short id, depending on the type.
    id: str
    name: str
    url: str
    created_at: datetime | None
    created_by: ResourceCreator | None
