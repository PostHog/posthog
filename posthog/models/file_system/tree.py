from collections.abc import Callable
from typing import Protocol

from django.db import connection, transaction
from django.db.models import Q, QuerySet

from rest_framework.exceptions import NotFound

from posthog.exceptions import Conflict
from posthog.models.file_system.constants import DEFAULT_SURFACE, UNFILED_FILE_SYSTEM_TYPES, surface_q
from posthog.models.file_system.file_system import FileSystem, join_path, split_path
from posthog.models.file_system.file_system_shortcut import FileSystemShortcut
from posthog.models.team import Team
from posthog.models.user import User


class FileRowFilter(Protocol):
    """Narrows file rows, such as to the ones a person may see."""

    def __call__(self, queryset: QuerySet, /) -> QuerySet: ...


class FileSystemTree:
    """The path-keeping writes on one project's file tree, for one surface.

    The file system API writes through this class, and so does a product that owns a folder. A rename
    then takes the same locks and applies the same merge rule from every caller.
    """

    def __init__(self, *, team: Team, surface: str = DEFAULT_SURFACE, environment: Q | None = None) -> None:
        self.team = team
        self.surface = surface
        self._environment = environment if environment is not None else Q(team_id=team.id)

    def scope_by_project(self, queryset: QuerySet) -> QuerySet:
        """
        Show all objects belonging to the project, restricted to this tree's surface.
        """
        return queryset.filter(surface_q(self.surface), team__project_id=self.team.project_id)

    def scope_by_project_and_environment(self, queryset: QuerySet) -> QuerySet:
        """
        Show all objects belonging to the project, except for hog functions, which are scoped by team.
        """
        queryset = self.scope_by_project(queryset)
        # type !~ 'hog_function/.*' or team = $current
        return queryset.filter(self._environment | ~Q(type__startswith="hog_function/"))

    def lock_file_rows(self, rows: Q, *, without_meta: bool = False) -> list[FileSystem]:
        """The only row lock a file system write takes on file rows, so every write locks in one order.

        A write collects every file row it changes or counts first, and locks them here in one statement in
        id order, which is also the order the file sync updates rows in. A caller that only deletes or counts
        the rows passes `without_meta`.
        """
        locked = (
            FileSystem.objects.select_for_update(of=("self",))
            .filter(rows, team__project_id=self.team.project_id)
            .order_by("id")
        )
        return list(locked.defer("meta") if without_meta else locked)

    def assure_parent_folders(self, path: str, created_by: User, team: Team | None = None) -> None:
        """
        Ensure that all parent folders for the given path exist for the provided team.
        For example, if the path is "a/b/c/d", this will ensure that "a", "a/b", and "a/b/c"
        all exist as folder type FileSystem entries.
        """
        segments = split_path(path)
        for depth_index in range(1, len(segments)):
            parent_path = join_path(segments[:depth_index])
            parent_q = self.scope_by_project(FileSystem.objects.filter(path=parent_path))
            if not parent_q.exists():
                FileSystem.objects.create(
                    team=team or self.team,
                    path=parent_path,
                    depth=depth_index,
                    type="folder",
                    created_by=created_by,
                    surface=self.surface,
                )

    def move_folder_shortcuts(self, old_path: str, new_path: str, team_id: int) -> None:
        shortcuts = self.scope_by_project(
            FileSystemShortcut.objects.filter(team_id=team_id, type="folder", ref=old_path)
        )
        shortcuts.filter(path=join_path([split_path(old_path)[-1]])).update(path=join_path([split_path(new_path)[-1]]))
        shortcuts.update(ref=new_path)

    def reject_folder_at(self, path: str, moved: FileSystem | None = None) -> None:
        """Raise `folder_exists` when another folder holds `path`. Call it inside a transaction.

        The advisory lock makes two writers that want the same path run one after the other, so the
        second one sees the first one's folder.
        """
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                [f"file-system-folder-path:{self.team.project_id}:{path}"],
            )
        taken = self.scope_by_project_and_environment(FileSystem.objects.filter(path=path, type="folder"))
        if moved is not None:
            taken = taken.exclude(pk=moved.pk)
        if taken.exists():
            raise Conflict("A folder with this name already exists.", code="folder_exists")

    def create_folder(self, path: str, *, created_by: User) -> FileSystem:
        """Create the folder at `path`, with its parents. Raise `folder_exists` when the path is taken."""
        with transaction.atomic():
            self.reject_folder_at(path)
            self.assure_parent_folders(path, created_by)
            return FileSystem.objects.create(
                team=self.team,
                path=path,
                depth=len(split_path(path)),
                type="folder",
                created_by=created_by,
                shortcut=False,
                surface=self.surface,
            )

    def _move_folder(
        self, instance: FileSystem, children: list[FileSystem], new_path: str, *, user: User, reject_merge: bool
    ) -> None:
        """Move a locked folder row and its locked children to `new_path`, or merge it into a folder there."""
        old_path = instance.path
        if reject_merge:
            self.reject_folder_at(new_path, instance)
        self.assure_parent_folders(new_path, user)
        for file in children:
            old_child_path = file.path
            file.path = new_path + file.path[len(instance.path) :]
            file.depth = len(split_path(file.path))
            file.save()
            if file.type == "folder":
                self.move_folder_shortcuts(old_child_path, file.path, file.team_id)

        self.move_folder_shortcuts(old_path, new_path, instance.team_id)

        targets = self.scope_by_project_and_environment(FileSystem.objects.filter(path=new_path).all())
        # We're a folder, and we're moving into a folder with the same name. Delete one.
        if any(target.type == "folder" for target in targets):
            if reject_merge:
                raise Conflict("A folder with this name already exists.", code="folder_exists")
            # TODO: merge access controls once those are in place
            instance.delete()
        else:
            instance.path = new_path
            instance.depth = len(split_path(instance.path))
            instance.save()

    def move(
        self,
        instance: FileSystem,
        new_path: str,
        *,
        user: User,
        reject_merge: bool = False,
        visible: Callable[[QuerySet], QuerySet] | None = None,
    ) -> FileSystem:
        """Move a file or a folder to `new_path`, and a folder's children with it.

        `visible` narrows the children that move to the ones the mover may see. The children it drops
        stay at their old path. Without `reject_merge`, a folder that lands on another folder's path
        merges into it, and the moved folder's own row is deleted.
        """
        with transaction.atomic():
            # Lock the moved row and, for a folder, the exact rows under it this move saves, in
            # one statement. A row filed into the folder after the read is not locked and stays where it is.
            rows = Q(pk=instance.pk)
            if instance.type == "folder":
                children_queryset = self.scope_by_project_and_environment(
                    FileSystem.objects.filter(path__startswith=f"{instance.path}/")
                ).exclude(type__in=UNFILED_FILE_SYSTEM_TYPES)
                if visible is not None:
                    children_queryset = visible(children_queryset)
                rows |= Q(
                    path__startswith=f"{instance.path}/", pk__in=list(children_queryset.values_list("pk", flat=True))
                )
            locked = self.lock_file_rows(rows)
            moved = next((row for row in locked if row.pk == instance.pk), None)
            if moved is None:
                raise NotFound()
            if (moved.type, moved.path) != (instance.type, instance.path):
                raise Conflict(
                    "This item changed while you were moving it. Refresh and try again.", code="file_changed"
                )
            instance = moved
            old_path = instance.path
            if instance.type == "folder":
                children = [row for row in locked if row.pk != instance.pk]
                self._move_folder(instance, children, new_path, user=user, reject_merge=reject_merge)
            else:
                self.assure_parent_folders(new_path, user)
                instance.path = new_path
                instance.depth = len(split_path(instance.path))
                instance.save()

        # Repair folder tree for items we *didn't* move (hog functions in other teams under the moved folder).
        # The tree hides unfiled rows, so an unfiled leftover gets no folder that would look empty.
        leftovers = self.scope_by_project(FileSystem.objects.filter(path__startswith=f"{old_path}/")).exclude(
            type__in=UNFILED_FILE_SYSTEM_TYPES
        )
        first_leftover = leftovers.first()
        if first_leftover:
            created_by = instance.created_by or user
            self.assure_parent_folders(first_leftover.path, created_by, first_leftover.team)

        return instance
