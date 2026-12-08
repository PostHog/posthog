"""Whether a canvas may read data through its viewer: only what the author of its code could read too."""

import json
import hashlib
from typing import Any
from uuid import UUID

from django.core.cache import cache

from rest_framework import status

from posthog.api.query_access_check import UnverifiableQueryError, denied_query_resources, viewable_insight_query
from posthog.models import Team, User
from posthog.query_creator_access import CreatorLeftOrganizationError, assert_creator_can_run

from products.access_control.backend.facade.api import read_access_fingerprint
from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.canvas.backend.facade.contracts import CanvasRequestRejected
from products.canvas.backend.models import CanvasSourceVersion

_ANSWER_CACHE_SECONDS = 60 * 60

_PUBLISHER_GONE = "This canvas can't load data: the person who published this version is no longer in the organization."
_PUBLISHER_NO_PROJECT_ACCESS = (
    "This canvas can't load data: the person who published this version no longer has access to this project."
)


def check_read_access(
    team_id: int,
    canvas_id: UUID,
    version_id: UUID | None,
    *,
    query: dict[str, Any] | None = None,
    insight_short_id: str | None = None,
    draft: bool = False,
) -> None:
    """Raise CanvasRequestRejected unless whoever published the rendered version may make the same read.

    Reads run with the viewer's access. Without this check, a member could publish a canvas that reads
    data only its viewers can see and pass the results back through state or captured events.

    `draft` is for the source editor, which checks the edited project's declarations itself and so may
    read what the draft declares before it is published. Access is still checked against the base version.
    """
    version = (
        CanvasSourceVersion.objects.for_team(team_id)
        .select_related("created_by")
        .filter(id=version_id, canvas_id=canvas_id)
        .first()
        if version_id is not None
        else None
    )
    if version is None:
        raise CanvasRequestRejected(status.HTTP_404_NOT_FOUND, "This canvas version does not exist.")
    posthog_capabilities = (version.capabilities or {}).get("posthog") or {}
    if not draft and query is not None and not posthog_capabilities.get("inlineQueries"):
        raise CanvasRequestRejected(status.HTTP_403_FORBIDDEN, "Inline queries are not allowed by this canvas.")
    if (
        not draft
        and insight_short_id is not None
        and insight_short_id not in (posthog_capabilities.get("insights") or [])
    ):
        raise CanvasRequestRejected(
            status.HTTP_403_FORBIDDEN, f'Insight "{insight_short_id}" is not declared by this canvas.'
        )

    publisher = version.created_by
    team = Team.objects.get(pk=team_id)

    try:
        assert_creator_can_run(publisher, team)
    except CreatorLeftOrganizationError:
        raise CanvasRequestRejected(status.HTTP_403_FORBIDDEN, _PUBLISHER_GONE)
    except UserAccessControlError:
        raise CanvasRequestRejected(status.HTTP_403_FORBIDDEN, _PUBLISHER_NO_PROJECT_ACCESS)
    assert publisher is not None

    read_query = query
    if insight_short_id is not None:
        read_query = viewable_insight_query(publisher, team, insight_short_id)
        if read_query is None:
            raise CanvasRequestRejected(
                status.HTTP_403_FORBIDDEN,
                f"This canvas can't load insight \"{insight_short_id}\": it doesn't exist, has no saved query, "
                "or the person who published this version can't view it.",
            )
    assert read_query is not None
    try:
        denied = _denied_resources(publisher, team, read_query)
    except UnverifiableQueryError as e:
        raise CanvasRequestRejected(
            status.HTTP_403_FORBIDDEN,
            f"This canvas can't run this query because its access can't be checked. {e.reason}",
        )
    if denied:
        names = ", ".join(f"`{name}`" for name in denied)
        raise CanvasRequestRejected(
            status.HTTP_403_FORBIDDEN,
            f"This canvas can't read {names}: the person who published this version doesn't have access.",
        )


def _denied_resources(publisher: User, team: Team, query: dict[str, Any]) -> list[str]:
    # Compiling the query as the publisher builds their whole schema, so the answer is cached.
    # The fingerprint changes with any access rule, role or membership change, which drops stale answers.
    fingerprint = read_access_fingerprint(user=publisher, team=team)
    digest = hashlib.sha256(
        json.dumps([fingerprint, query], sort_keys=True, default=str).encode(), usedforsecurity=False
    ).hexdigest()
    key = f"canvas_read_access:{team.pk}:{publisher.pk}:{digest}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    denied = denied_query_resources(publisher, team, [query], strict=True)
    cache.set(key, denied, _ANSWER_CACHE_SECONDS)
    return denied
