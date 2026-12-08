"""Whether a canvas runs isolated for one viewer.

Canvas code reads data with each viewer's own access. That is only safe to combine with the ways a
canvas passes data on (shared state, captured events, actions, tools, agent requests) when the people
who wrote the code could read the same data themselves. For any other viewer the canvas still renders
and reads, but those ways out are closed.
"""

from uuid import UUID

from django.db.models import Q

from posthog.models import Team, User

from products.access_control.backend.facade.api import reads_the_same_data
from products.canvas.backend.models import Canvas, CanvasSourceVersion

ISOLATED_DETAIL = (
    "This canvas can't save shared state, capture events or make changes for you, because your data access "
    "differs from that of the people who wrote it. It can still show your data and keep your own state."
)


def canvas_is_isolated(team: Team, canvas_id: UUID, viewer: User) -> bool:
    """Whether `viewer` runs the canvas isolated: someone who wrote its code may not read what the viewer reads.

    The code a viewer runs is the head version, the version behind the live build, or a staged draft,
    so the authors of all of them count.
    """
    canvas = (
        Canvas.objects.unscoped()
        .filter(team_id=team.pk, id=canvas_id)
        .values_list("current_source_version_id", "published_build__source_version_id")
        .first()
    )
    running_version_ids = [version_id for version_id in canvas or () if version_id is not None]
    author_ids = set(
        CanvasSourceVersion.objects.for_team(team.pk)
        .filter(Q(id__in=running_version_ids) | Q(draft=True), canvas_id=canvas_id)
        .values_list("created_by_id", flat=True)
    )
    if author_ids <= {viewer.pk}:
        return False
    other_ids = author_ids - {viewer.pk, None}
    authors: list[User | None] = [*User.objects.filter(id__in=other_ids)]
    if None in author_ids or len(authors) < len(other_ids):
        # An author whose account is gone can't be compared, so only a team without access rules passes.
        authors.append(None)
    return not all(reads_the_same_data(user=viewer, other=author, team=team) for author in authors)
