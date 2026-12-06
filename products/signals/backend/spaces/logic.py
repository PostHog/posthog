"""Create, rename and delete spaces, and manage their goals and their scouts."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Sequence
from uuid import UUID

from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q, QuerySet

from rest_framework import serializers

from posthog.models import Team, User
from posthog.models.file_system.file_system import FileSystem, escape_path, split_path
from posthog.models.file_system.tree import FileSystemTree
from posthog.utils import absolute_uri

from products.notebooks.backend.facade import api as notebooks
from products.notebooks.backend.facade.content import markdown_with_title
from products.product_analytics.backend.facade import api as product_analytics
from products.signals.backend.constants import SYSTEM_SCOUT_NAMES
from products.signals.backend.models import SignalReport, SignalScoutConfig
from products.signals.backend.spaces.contracts import Goal, GoalDraft, GoalInsight, Space, SpaceCounts
from products.signals.backend.spaces.models import SignalSpace, SignalSpaceGoal, SignalSpaceReport, SignalSpaceSpec

# The file system keeps these two top-level folders for itself. The Library refuses them in
# `RESERVED_COLLECTION_NAMES` (products/today/frontend/analytics/todayAnalyticsLogic.ts).
RESERVED_COLLECTION_NAMES = frozenset({"Unfiled", "Users"})

# A report counts as open while the pipeline or a person can still act on it.
OPEN_REPORT_STATUSES = (
    SignalReport.Status.POTENTIAL,
    SignalReport.Status.CANDIDATE,
    SignalReport.Status.IN_PROGRESS,
    SignalReport.Status.PENDING_INPUT,
    SignalReport.Status.READY,
    SignalReport.Status.MONITORING,
)
OPEN_SPEC_STATES = (
    SignalSpaceSpec.State.PROPOSED,
    SignalSpaceSpec.State.DRAFT,
    SignalSpaceSpec.State.READY,
    SignalSpaceSpec.State.BUILDING,
)

CONTEXT_TEMPLATE = """## What this space is for

## Where it lives
Repositories and paths, URLs or screens, and the events that matter here.

## What good looks like

## What to ignore

## Learned
Scouts add dated lines here. Edit or remove anything that is wrong.

## Open questions
"""

_MAX_NOTEBOOK_TITLE_LENGTH = 256


def canonical_team(team: Team) -> Team:
    """The team that owns a project's spaces. A child environment resolves to its parent."""
    return team.parent_team or team


def space_name(space: SignalSpace) -> str:
    """The space's name, which is the name of its collection."""
    return split_path(space.collection.path)[-1]


def validate_space_name(name: str) -> str:
    """Return the name trimmed, or refuse a name that cannot be a top-level folder.

    The error carries no field name, because a serializer's `validate_name` adds it.
    """
    name = name.strip()
    if not name:
        raise serializers.ValidationError("Give the space a name.")
    if "/" in name or "\\" in name:
        raise serializers.ValidationError("A space name cannot contain a slash.")
    if name in RESERVED_COLLECTION_NAMES:
        raise serializers.ValidationError(f"“{name}” is a reserved name. Choose another name.")
    return name


def _checked_space_name(name: str) -> str:
    try:
        return validate_space_name(name)
    except serializers.ValidationError as error:
        raise serializers.ValidationError({"name": error.detail})


def prune_orphaned_spaces(team_id: int) -> None:
    """Delete the team's spaces whose collection is gone.

    A raw delete of a folder row skips Django's cascade and leaves the space row behind.
    `SignalSpace.live` already hides such a row. Deleting it here also removes its goals and
    links, and detaches its scouts.
    """
    # `create_space` takes the collection from the space's own team, so the team filter drops no live collection.
    orphans = SignalSpace.objects.for_team(team_id).filter(
        ~Exists(FileSystem.objects.filter(pk=OuterRef("collection_id"), team_id=OuterRef("team_id")))
    )
    with transaction.atomic():
        for space_id in list(orphans.order_by("pk").values_list("pk", flat=True)):
            try:
                orphan = _lock_for_delete(orphans, space_id)
            except SignalSpace.DoesNotExist:
                # Another request deleted it after the read.
                continue
            orphan.delete()


def _lock_for_delete(spaces: QuerySet[SignalSpace], space_id: UUID) -> SignalSpace:
    """Lock the space row, then its spec rows in id order, before Django's cascade deletes them.

    The cascade deletes the specs' evidence and sets the scouts' space to null before it deletes the
    specs. A spec update locks its spec row first and then changes its evidence, and a scout's spec
    update locks the scout row last. Locking the spec rows here, before the cascade starts, gives
    both writes the same order as this delete.
    """
    space = spaces.select_for_update(of=("self",)).get(pk=space_id)
    list(
        SignalSpaceSpec.all_teams.filter(space_id=space.pk)
        .order_by("pk")
        .select_for_update()
        .values_list("pk", flat=True)
    )
    return space


def create_space(
    *,
    team: Team,
    user: User,
    name: str | None = None,
    collection_id: UUID | None = None,
    description: str = "",
    visible: Callable[[QuerySet], QuerySet] | None = None,
) -> SignalSpace:
    """Create a space on a new collection named `name`, or on the existing collection `collection_id`.

    `visible` narrows file rows to the ones the person may see. A collection it drops cannot be
    adopted. Raises `Conflict` with code `folder_exists` when the name is taken.
    """
    if (name is None) == (collection_id is None):
        raise serializers.ValidationError("Give a name for a new collection, or the ID of an existing one.")
    team = canonical_team(team)
    tree = FileSystemTree(team=team)
    with transaction.atomic():
        prune_orphaned_spaces(team.id)
        if collection_id is not None:
            collection = _adoptable_collection(tree, team, collection_id, visible=visible)
        else:
            assert name is not None
            collection = tree.create_folder(escape_path(_checked_space_name(name)), created_by=user)
        title = f"{split_path(collection.path)[-1]} context"[:_MAX_NOTEBOOK_TITLE_LENGTH]
        notebook = notebooks.create_markdown_notebook_in_folder(
            team.id,
            title=title,
            markdown=markdown_with_title(title, CONTEXT_TEMPLATE),
            folder=collection.path,
            user_id=user.id,
            created_by_id=user.id,
        )
        space = SignalSpace(
            team=team,
            collection=collection,
            description=description,
            context_notebook_id=notebook.id,
            created_by=user,
        )
        space.save()
    return space


def _adoptable_collection(
    tree: FileSystemTree, team: Team, collection_id: UUID, *, visible: Callable[[QuerySet], QuerySet] | None
) -> FileSystem:
    # The row lock makes two requests that adopt the same collection run one after the other,
    # so the second one finds the first one's space and gets a 400, not a unique violation.
    # Only a folder of the space's own team qualifies. A folder of a sibling environment would let
    # every member of this team read and rename a folder that the Library may hide from them.
    locked = tree.lock_file_rows(Q(pk=collection_id, team_id=team.id), without_meta=True)
    collection = next(iter(locked), None)
    reachable = tree.scope_by_project(FileSystem.objects.filter(pk=collection_id, team_id=team.id))
    if visible is not None:
        reachable = visible(reachable)
    # A folder the person cannot see gets the same answer as a folder that does not exist.
    if collection is None or not reachable.exists():
        raise serializers.ValidationError({"collection_id": "No collection with this ID in this project."})
    segments = split_path(collection.path)
    if collection.type != "folder" or collection.shortcut or len(segments) != 1 or collection.depth != 1:
        raise serializers.ValidationError({"collection_id": "Only a top-level folder can become a space."})
    try:
        validate_space_name(segments[0])
    except serializers.ValidationError as error:
        raise serializers.ValidationError({"collection_id": error.detail})
    if SignalSpace.objects.for_team(team.id).filter(collection_id=collection.pk).exists():
        raise serializers.ValidationError({"collection_id": "This collection already has a space."})
    return collection


def update_space(
    space: SignalSpace,
    *,
    team: Team,
    user: User,
    name: str | None = None,
    description: str | None = None,
    visible: Callable[[QuerySet], QuerySet] | None = None,
) -> SignalSpace:
    """Rename the space's collection, change its description, or both.

    A rename moves the files in the collection that `visible` keeps. Files that the person cannot
    see stay at their old path, as with a rename in the Library. Raises `Conflict` with code
    `folder_exists` when another folder holds the new name, and merges nothing. Raises
    `SignalSpace.DoesNotExist` when the space was deleted after the caller read it.
    """
    # Saved on a rename too, so that `updated_at` moves when the name does.
    update_fields = ["updated_at"]
    with transaction.atomic():
        if name is not None:
            new_path = escape_path(_checked_space_name(name))
            if new_path != space.collection.path:
                FileSystemTree(team=canonical_team(team)).move(
                    space.collection, new_path, user=user, reject_merge=True, visible=visible
                )
        # No write holds the space row while it waits for a file row. A Library delete of the
        # collection locks the folder row and then deletes the space through the cascade, so a
        # rename that locked the space first would deadlock with it. The move above has locked
        # its file rows, so the space row comes last. NO KEY UPDATE lets report links go on being
        # inserted into the space, and `of` leaves the joined folder row to the move's own locks.
        space = SignalSpace.live(space.team_id).select_for_update(no_key=True, of=("self",)).get(pk=space.pk)
        if description is not None:
            space.description = description
            update_fields.append("description")
        space.save(update_fields=update_fields)
    return space


def delete_space(space: SignalSpace) -> None:
    """Delete the space and its Self-driving data. The collection and every file in it stay.

    Raises `SignalSpace.DoesNotExist` when the space was deleted after the caller read it.
    """
    with transaction.atomic():
        # Django collects the dependent rows before it deletes the space row. The full lock stops a
        # report link from being committed between the two, which would fail the foreign key at commit.
        # Taking the space row first breaks no lock order, because this write locks no file row.
        _lock_for_delete(SignalSpace.live(space.team_id), space.pk).delete()


def count_space_contents(space_ids: Collection[UUID], *, report_team_id: int, reader: User) -> dict[UUID, SpaceCounts]:
    """The counts for each of these spaces. The number of queries does not grow with the set.

    A space belongs to the canonical team, but reports belong to one environment, so
    `open_reports` counts only the reports of team `report_team_id`. `open_specs` counts the open
    specs that the spec list shows `reader`: a spec whose notebook is in the trash or hidden from
    the reader is left out.
    """
    if not space_ids:
        return {}
    open_reports = _count_by_space(
        SignalSpaceReport.all_teams.filter(
            space_id__in=space_ids, report__team_id=report_team_id, report__status__in=OPEN_REPORT_STATUSES
        )
    )
    scouts = _count_by_space(SignalScoutConfig.all_teams.filter(space_id__in=space_ids))
    open_specs = _count_open_specs(space_ids, reader=reader)
    return {
        space_id: SpaceCounts(
            open_reports=open_reports.get(space_id, 0),
            scouts=scouts.get(space_id, 0),
            open_specs=open_specs.get(space_id, 0),
        )
        for space_id in space_ids
    }


def _count_by_space(queryset: QuerySet[SignalSpaceReport] | QuerySet[SignalScoutConfig]) -> dict[UUID, int]:
    return dict(queryset.values("space_id").annotate(count=Count("id")).values_list("space_id", "count"))


def _count_open_specs(space_ids: Collection[UUID], *, reader: User) -> dict[UUID, int]:
    rows = list(
        SignalSpaceSpec.all_teams.filter(space_id__in=space_ids, state__in=OPEN_SPEC_STATES).values_list(
            "space_id", "team_id", "notebook_id"
        )
    )
    notebook_ids_by_team: dict[int, list[UUID]] = {}
    for _, team_id, notebook_id in rows:
        notebook_ids_by_team.setdefault(team_id, []).append(notebook_id)
    shown: set[UUID] = set()
    for team_id, notebook_ids in notebook_ids_by_team.items():
        shown.update(notebooks.live_notebook_headers(team_id, notebook_ids, user_id=reader.pk))
    return dict(Counter(space_id for space_id, _, notebook_id in rows if notebook_id in shown))


def describe_spaces(spaces: Sequence[SignalSpace], *, team: Team, user: User) -> list[Space]:
    """Each space with its goals and counts, as `user` may read it. The query count does not grow with the list.

    `team` is the team of the request. Insights are read from it, and the spaces from its canonical team.
    """
    space_ids = [space.id for space in spaces]
    goals_by_space: dict[UUID, list[SignalSpaceGoal]] = {space_id: [] for space_id in space_ids}
    for goal in SignalSpaceGoal.all_teams.filter(space_id__in=space_ids).order_by("position", "created_at", "id"):
        goals_by_space[goal.space_id].append(goal)
    all_goals = [goal for goals in goals_by_space.values() for goal in goals]
    insights = _viewable_goal_insights(all_goals, team=team, user=user)
    counts = count_space_contents(space_ids, report_team_id=team.id, reader=user)
    notebook_short_ids = notebooks.live_notebook_short_ids(
        canonical_team(team).id, [space.context_notebook_id for space in spaces if space.context_notebook_id]
    )
    creators = User.objects.in_bulk({space.created_by_id for space in spaces if space.created_by_id})
    return [
        Space(
            id=space.id,
            name=space_name(space),
            description=space.description,
            collection_id=space.collection_id,
            collection_path=space.collection.path,
            context_notebook_short_id=(
                notebook_short_ids.get(space.context_notebook_id) if space.context_notebook_id else None
            ),
            goals=[_describe_goal(goal, insights) for goal in goals_by_space[space.id]],
            counts=counts.get(space.id, SpaceCounts()),
            created_by=creators.get(space.created_by_id),
            created_at=space.created_at,
            updated_at=space.updated_at,
        )
        for space in spaces
    ]


def describe_space(space: SignalSpace, *, team: Team, user: User) -> Space:
    return describe_spaces([space], team=team, user=user)[0]


def describe_goals(goals: Sequence[SignalSpaceGoal], *, team: Team, user: User) -> list[Goal]:
    insights = _viewable_goal_insights(goals, team=team, user=user)
    return [_describe_goal(goal, insights) for goal in goals]


def _viewable_goal_insights(goals: Sequence[SignalSpaceGoal], *, team: Team, user: User) -> dict[int, GoalInsight]:
    insight_ids = {goal.insight_id for goal in goals if goal.insight_id is not None}
    return {
        insight.id: GoalInsight(
            short_id=insight.short_id,
            name=insight.name or "Untitled insight",
            url=absolute_uri(f"/project/{team.project_id}/insights/{insight.short_id}"),
        )
        for insight in product_analytics.viewable_insights(team=team, user=user, insight_ids=insight_ids)
    }


def _describe_goal(goal: SignalSpaceGoal, insights: dict[int, GoalInsight]) -> Goal:
    return Goal(
        id=goal.id,
        text=goal.text,
        position=goal.position,
        insight=insights.get(goal.insight_id) if goal.insight_id is not None else None,
    )


def _resolve_insight_ids(short_ids: Collection[str], *, team: Team, user: User) -> dict[str, int]:
    """The ID of each insight that `user` may view, by short ID. Refuses a short ID with no such insight."""
    if not short_ids:
        return {}
    candidate_ids = product_analytics.insight_ids_by_short_ids(team_id=team.id, short_ids=short_ids)
    found = {
        insight.short_id: insight.id
        for insight in product_analytics.viewable_insights(team=team, user=user, insight_ids=candidate_ids)
    }
    missing = sorted(set(short_ids) - set(found))
    if missing:
        raise serializers.ValidationError(
            {"insight_short_id": f"No saved insight with the short ID {', '.join(missing)} in this project."}
        )
    return found


def _locked_goals(space: SignalSpace) -> list[SignalSpaceGoal]:
    """The space's goals in order. Locks the space row, so that two goal writes run one after the other.

    Raises `SignalSpace.DoesNotExist` when the space was deleted, or its collection left the top level, after the
    caller read it.
    """
    SignalSpace.live(space.team_id).select_for_update(no_key=True, of=("self",)).get(pk=space.pk)
    return list(SignalSpaceGoal.all_teams.filter(space_id=space.pk).order_by("position", "created_at", "id"))


def _renumber(goals: Sequence[SignalSpaceGoal]) -> None:
    for position, goal in enumerate(goals):
        if goal.position != position:
            goal.position = position
            goal.save(update_fields=["position", "updated_at"])


def _move_to(goals: list[SignalSpaceGoal], goal: SignalSpaceGoal, position: int | None) -> None:
    """Put `goal` at `position` in the list, or at the end when there is no position."""
    remaining = [other for other in goals if other.pk != goal.pk]
    index = len(remaining) if position is None else max(0, min(position, len(remaining)))
    goals[:] = [*remaining[:index], goal, *remaining[index:]]


def create_goal(
    space: SignalSpace, *, draft: GoalDraft, position: int | None = None, team: Team, user: User
) -> SignalSpaceGoal:
    """Add a goal at `position`, or at the end. The goals after it move down by one."""
    insight_ids = _resolve_insight_ids([draft.insight_short_id] if draft.insight_short_id else [], team=team, user=user)
    with transaction.atomic():
        goals = _locked_goals(space)
        if len(goals) >= SignalSpaceGoal.MAX_PER_SPACE:
            raise serializers.ValidationError(
                f"A space holds at most {SignalSpaceGoal.MAX_PER_SPACE} goals. Remove one first."
            )
        goal = SignalSpaceGoal(
            team_id=space.team_id,
            space=space,
            text=draft.text,
            insight_id=insight_ids.get(draft.insight_short_id) if draft.insight_short_id else None,
            # Past the last goal, so that the save never collides with a position `_renumber` assigns.
            position=len(goals),
            created_by=user,
        )
        goal.save()
        _move_to(goals, goal, position)
        _renumber(goals)
    return goal


def update_goal(
    space: SignalSpace,
    goal_id: UUID,
    *,
    text: str | None = None,
    insight_short_id: str | None = None,
    clear_insight: bool = False,
    position: int | None = None,
    team: Team,
    user: User,
) -> SignalSpaceGoal:
    """Change a goal's text, insight or place in the list. Raises `SignalSpaceGoal.DoesNotExist`."""
    insight_ids = _resolve_insight_ids([insight_short_id] if insight_short_id else [], team=team, user=user)
    with transaction.atomic():
        goals = _locked_goals(space)
        goal = next((candidate for candidate in goals if candidate.pk == goal_id), None)
        if goal is None:
            raise SignalSpaceGoal.DoesNotExist()
        if text is not None:
            goal.text = text
        if clear_insight:
            goal.insight_id = None
        elif insight_short_id:
            goal.insight_id = insight_ids[insight_short_id]
        goal.save(update_fields=["text", "insight", "updated_at"])
        if position is not None:
            _move_to(goals, goal, position)
            _renumber(goals)
    return goal


def delete_goal(space: SignalSpace, goal_id: UUID) -> None:
    """Remove a goal and close the gap it leaves. Raises `SignalSpaceGoal.DoesNotExist`."""
    with transaction.atomic():
        goals = _locked_goals(space)
        goal = next((candidate for candidate in goals if candidate.pk == goal_id), None)
        if goal is None:
            raise SignalSpaceGoal.DoesNotExist()
        # Collected before the delete, which sets the deleted goal's pk to None.
        remaining = [other for other in goals if other.pk != goal_id]
        goal.delete()
        _renumber(remaining)


def replace_goals(
    space: SignalSpace, drafts: Sequence[GoalDraft], *, team: Team, user: User | None, created_by: User | None
) -> None:
    """Replace every goal of the space with `drafts`, in order.

    Insights resolve with the access of `user`, and the goals record `created_by` as their author.
    """
    if len(drafts) > SignalSpaceGoal.MAX_PER_SPACE:
        raise serializers.ValidationError({"goals": f"A space holds at most {SignalSpaceGoal.MAX_PER_SPACE} goals."})
    short_ids = {draft.insight_short_id for draft in drafts if draft.insight_short_id}
    if short_ids and user is None:
        raise serializers.ValidationError({"goals": "A goal can carry an insight only when a person is acting."})
    insight_ids = _resolve_insight_ids(short_ids, team=team, user=user) if user is not None else {}
    with transaction.atomic():
        _locked_goals(space)
        SignalSpaceGoal.all_teams.filter(space_id=space.pk).delete()
        SignalSpaceGoal.all_teams.bulk_create(
            SignalSpaceGoal(
                team_id=space.team_id,
                space=space,
                text=draft.text,
                insight_id=insight_ids.get(draft.insight_short_id) if draft.insight_short_id else None,
                position=position,
                created_by=created_by,
            )
            for position, draft in enumerate(drafts)
        )


def attach_scouts(space: SignalSpace, scout_ids: Collection[UUID]) -> None:
    """Put these scouts in the space, all or none. A scout that is in another space moves here.

    Raises `SignalSpace.DoesNotExist` when the space was deleted after the caller read it.
    """
    # The scout pickers leave the built-in scouts out, so a request that names one gets the same refusal
    # as an unknown scout. A built-in scout in a space would also let a space delete wait,
    # through its config row, for the first-space setup's run row.
    scouts = (
        SignalScoutConfig.objects.for_team(space.team_id, canonical=True)
        .filter(id__in=scout_ids)
        .exclude(skill_name__in=SYSTEM_SCOUT_NAMES)
    )
    with transaction.atomic():
        # The space row comes before the scout rows, in the order a space delete takes them when it
        # detaches its scouts, so the two cannot deadlock. A space deleted meanwhile raises
        # `SignalSpace.DoesNotExist` here, not a foreign key failure at commit.
        SignalSpace.live(space.team_id).select_for_update(no_key=True, of=("self",)).get(pk=space.pk)
        # Locked, so that a scout deleted after the check cannot leave the request half applied.
        found = set(scouts.select_for_update().order_by("id").values_list("id", flat=True))
        missing = sorted(str(scout_id) for scout_id in set(scout_ids) - found)
        if missing:
            raise serializers.ValidationError(
                {"scout_ids": f"No scout with the ID {', '.join(missing)} in this project."}
            )
        # `update` writes no activity log entry. Which space a scout runs in is not part of the audit trail.
        scouts.filter(id__in=found).update(space=space)


def detach_scout(space: SignalSpace, scout_id: UUID) -> None:
    """Take a scout out of the space. It keeps running project-wide. Raises `SignalScoutConfig.DoesNotExist`."""
    detached = (
        SignalScoutConfig.objects.for_team(space.team_id, canonical=True)
        .filter(id=scout_id, space=space)
        .update(space=None)
    )
    if not detached:
        raise SignalScoutConfig.DoesNotExist()
