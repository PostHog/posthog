"""
Facade API for notebooks.

This is the ONLY data-capability module other apps are allowed to import. It
accepts ids and primitives, calls domain logic (``logic.py``), and converts ORM
instances into framework-free contracts before returning.

Do NOT implement business logic here (use ``logic.py``), import DRF or HTTP
concerns, or return ORM instances or QuerySets.

Content-tree helpers live in ``facade.content``; collaborative-edit publishing
lives in ``facade.collab``.
"""

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.db import transaction

from asgiref.sync import sync_to_async

from posthog.constants import UserType

from .. import logic, markdown_migration

# NotebookCreationSource is re-exported here so cross-product callers can label their create
# source (e.g. notebooks.NotebookCreationSource.TEMPORAL_AGENT) without importing internals.
from ..analytics import NotebookCreationSource, capture_notebook_created, notebook_node_count
from ..models import Notebook, ResourceNotebook
from . import contracts

if TYPE_CHECKING:
    from posthog.models import User

    from products.access_control.backend.facade.user_access_control import UserAccessControl

MAX_NOTEBOOK_MIGRATION_BATCH_SIZE = markdown_migration.MAX_NOTEBOOK_MIGRATION_BATCH_SIZE


def _to_notebook_data(notebook: Notebook) -> contracts.NotebookData:
    return contracts.NotebookData(
        id=notebook.id,
        short_id=notebook.short_id,
        title=notebook.title,
        content=notebook.content,
        text_content=notebook.text_content,
        deleted=notebook.deleted,
        visibility=notebook.visibility,
        version=notebook.version,
        created_at=notebook.created_at,
        last_modified_at=notebook.last_modified_at,
        created_by_id=notebook.created_by_id,
        last_modified_by_id=notebook.last_modified_by_id,
    )


# --- Reads ---


def notebook_exists(team_id: int, short_id: str, *, include_deleted: bool = True) -> bool:
    return logic.notebook_exists(team_id, short_id, include_deleted=include_deleted)


async def anotebook_exists(team_id: int, short_id: str, *, include_deleted: bool = True) -> bool:
    return await logic.anotebook_exists(team_id, short_id, include_deleted=include_deleted)


def get_notebook(team_id: int, short_id: str, *, include_deleted: bool = False) -> contracts.NotebookData | None:
    notebook = logic.get_notebook(team_id, short_id, include_deleted=include_deleted)
    return _to_notebook_data(notebook) if notebook is not None else None


async def aget_notebook(team_id: int, short_id: str, *, include_deleted: bool = False) -> contracts.NotebookData | None:
    notebook = await logic.aget_notebook(team_id, short_id, include_deleted=include_deleted)
    return _to_notebook_data(notebook) if notebook is not None else None


def live_notebook_short_ids(team_id: int, notebook_ids: Iterable[UUID]) -> dict[UUID, str]:
    """The short ID of each of these notebooks, by notebook ID, in one query. Deleted notebooks are left out."""
    return logic.live_notebook_short_ids(team_id, notebook_ids)


def live_notebook_headers(
    team_id: int, notebook_ids: Iterable[UUID], *, user_id: int | None
) -> dict[UUID, contracts.NotebookHeader]:
    return logic.live_notebook_headers(team_id, notebook_ids, user_id=user_id)


def get_markdown_notebook(team_id: int, notebook_id: UUID, *, user_id: int | None) -> contracts.MarkdownNotebook | None:
    return logic.get_markdown_notebook(team_id, notebook_id, user_id=user_id)


def lock_notebook_for_edit(team_id: int, notebook_id: UUID, *, user_id: int | None) -> bool:
    return logic.lock_notebook_for_edit(team_id, notebook_id, user_id=user_id)


def replace_notebook_markdown(
    team_id: int,
    notebook_id: UUID,
    *,
    markdown: str,
    base_version: int,
    user_id: int | None,
    prepend_current_title: bool = False,
) -> contracts.MarkdownNotebook:
    return logic.replace_notebook_markdown(
        team_id,
        notebook_id,
        markdown=markdown,
        base_version=base_version,
        user_id=user_id,
        prepend_current_title=prepend_current_title,
    )


def rename_notebook(team_id: int, notebook_id: UUID, *, title: str, user_id: int | None) -> None:
    logic.rename_notebook(team_id, notebook_id, title=title, user_id=user_id)


def delete_notebook(team_id: int, notebook_id: UUID, *, user_id: int | None) -> None:
    logic.delete_notebook(team_id, notebook_id, user_id=user_id)


def get_notebook_short_ids_for_creator(project_id: int, user_id: int) -> list[str]:
    return logic.get_notebook_short_ids_for_creator(project_id, user_id)


def get_notebook_activity_summary(team_id: int, limit: int) -> contracts.NotebookActivitySummary:
    total, recent = logic.get_notebook_activity_summary(team_id, limit)
    return contracts.NotebookActivitySummary(
        total_count=total,
        recent=[
            contracts.NotebookRecent(
                short_id=row["short_id"],
                title=row["title"],
                last_modified_at=row["last_modified_at"],
            )
            for row in recent
        ],
    )


def get_markdown_notebook_migration_stats(
    team_id: int | None = None,
) -> contracts.MarkdownNotebookMigrationStats:
    return markdown_migration.get_markdown_notebook_migration_stats(team_id)


# --- Access control ---


async def acan_user_edit_notebook(team_id: int, short_id: str, *, user_access_control: "UserAccessControl") -> bool:
    return await logic.acan_user_edit_notebook(team_id, short_id, user_access_control)


# --- Writes ---


async def aupdate_notebook_content(
    team_id: int,
    short_id: str,
    *,
    content: dict[str, Any],
    title: str,
    text_content: str | None,
    user: "User",
) -> contracts.NotebookData | None:
    notebook = await logic.aupdate_notebook_content(
        team_id,
        short_id,
        content=content,
        title=title,
        text_content=text_content,
        user=user,
    )
    return _to_notebook_data(notebook) if notebook is not None else None


async def aupsert_notebook(
    team_id: int,
    short_id: str,
    *,
    created_by_id: int | None,
    user: "User",
    title: str,
    content: dict[str, Any],
    text_content: str | None = None,
    creation_source: str = NotebookCreationSource.MAX_AI,
    conversation_id: str | None = None,
    topic: str | None = None,
) -> tuple[contracts.NotebookData, bool]:
    notebook, created = await logic.aupsert_notebook(
        team_id,
        short_id,
        created_by_id=created_by_id,
        user=user,
        title=title,
        content=content,
        text_content=text_content,
    )
    if created:
        await sync_to_async(capture_notebook_created)(
            short_id=notebook.short_id,
            creation_source=creation_source,
            team_id=team_id,
            created_by_id=created_by_id,
            conversation_id=conversation_id,
            topic=topic,
            visibility=notebook.visibility,
            node_count=notebook_node_count(notebook.content),
        )
    return _to_notebook_data(notebook), created


def create_notebook(
    team_id: int,
    *,
    title: str | None,
    content: Any,
    text_content: str | None = None,
    created_by_id: int | None = None,
    last_modified_by_id: int | None = None,
    visibility: str = Notebook.Visibility.DEFAULT,
    creation_source: str = NotebookCreationSource.SERVER,
) -> contracts.NotebookData:
    notebook = logic.create_notebook(
        team_id,
        title=title,
        content=content,
        text_content=text_content,
        created_by_id=created_by_id,
        last_modified_by_id=last_modified_by_id,
        visibility=visibility,
    )
    transaction.on_commit(
        lambda: capture_notebook_created(
            short_id=notebook.short_id,
            creation_source=creation_source,
            team_id=team_id,
            created_by_id=created_by_id,
            visibility=notebook.visibility,
            node_count=notebook_node_count(notebook.content),
        )
    )
    return _to_notebook_data(notebook)


def create_markdown_notebook_in_folder(
    team_id: int,
    *,
    title: str,
    markdown: str,
    folder: str,
    user_id: int | None,
    created_by_id: int | None,
    creation_source: str = NotebookCreationSource.SERVER,
    replaces_notebook_id: UUID | None = None,
) -> contracts.NotebookData:
    """Create a markdown notebook filed in `folder`, a file system path, in place of the default notebooks folder.

    The notebook keeps the default visibility, because any other visibility removes its file system entry.
    A notebook that replaces `replaces_notebook_id`, deleted or not, starts at a version above that notebook's.
    Raises `NotebookCellLimitExceeded` when the markdown holds more cells than a notebook allows.
    """
    notebook = logic.create_markdown_notebook_in_folder(
        team_id,
        title=title,
        markdown=markdown,
        folder=folder,
        user_id=user_id,
        created_by_id=created_by_id,
        replaces_notebook_id=replaces_notebook_id,
    )
    transaction.on_commit(
        lambda: capture_notebook_created(
            short_id=notebook.short_id,
            creation_source=creation_source,
            team_id=team_id,
            created_by_id=created_by_id,
            visibility=notebook.visibility,
            node_count=notebook_node_count(notebook.content),
        )
    )
    return _to_notebook_data(notebook)


def migrate_notebooks_to_markdown(
    *,
    user: "User",
    team_id: int | None = None,
    dry_run: bool = True,
    batch_size: int | None = None,
    max_previews: int = 5,
) -> contracts.MarkdownNotebookMigrationResult:
    return markdown_migration.migrate_notebooks_to_markdown(
        user=user,
        team_id=team_id,
        dry_run=dry_run,
        batch_size=batch_size,
        max_previews=max_previews,
    )


def to_markdown_notebook_content(content: Any, *, organization_id: UUID) -> dict[str, Any] | None:
    return markdown_migration.to_markdown_notebook_content(content, organization_id=organization_id)


# --- Resource links (groups, accounts) ---


def get_group_notebook_short_id(group_id: int) -> str | None:
    return logic.get_group_notebook_short_id(group_id)


def group_has_notebook(group_id: int) -> bool:
    return logic.group_has_notebook(group_id)


def create_group_notebook(team_id: int, group_id: int, *, title: str | None, content: Any) -> contracts.NotebookData:
    notebook = logic.create_group_notebook(team_id, group_id, title=title, content=content)
    capture_notebook_created(
        short_id=notebook.short_id,
        creation_source=NotebookCreationSource.GROUP,
        team_id=team_id,
        visibility=notebook.visibility,
        node_count=notebook_node_count(notebook.content),
    )
    return _to_notebook_data(notebook)


def create_account_notebook(
    team_id: int,
    account_id: str | UUID,
    *,
    title: str | None,
    content: Any,
    text_content: str | None = None,
    created_by_id: int | None = None,
    last_modified_by_id: int | None = None,
) -> contracts.NotebookData:
    notebook = logic.create_account_notebook(
        team_id,
        account_id,
        title=title,
        content=content,
        text_content=text_content,
        created_by_id=created_by_id,
        last_modified_by_id=last_modified_by_id,
    )
    return _to_notebook_data(notebook)


def list_account_internal_notes(account_id: str | UUID) -> list[contracts.AccountNote]:
    return [
        contracts.AccountNote(title=link.notebook.title, short_id=link.notebook.short_id)
        for link in logic.list_account_internal_notes(account_id)
    ]


def _to_notebook_user(user) -> contracts.NotebookUserInfo | None:
    if user is None:
        return None
    return contracts.NotebookUserInfo(
        type=UserType(user.type),
        id=user.id,
        uuid=user.uuid,
        distinct_id=user.distinct_id,
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        is_email_verified=user.is_email_verified,
        hedgehog_config=user.hedgehog_config,
        role_at_organization=user.role_at_organization,
    )


def _notebook_tag_names(notebook: Notebook) -> list[str]:
    prefetched = getattr(notebook, "prefetched_tags", None)
    if prefetched is not None:
        return sorted(item.tag.name for item in prefetched)
    return sorted(notebook.tagged_items.values_list("tag__name", flat=True))


def _to_account_notebook(notebook: Notebook) -> contracts.AccountNotebook:
    return contracts.AccountNotebook(
        id=notebook.id,
        short_id=notebook.short_id,
        title=notebook.title,
        content=notebook.content,
        text_content=notebook.text_content,
        created_at=notebook.created_at,
        last_modified_at=notebook.last_modified_at,
        created_by=_to_notebook_user(notebook.created_by),
        last_modified_by=_to_notebook_user(notebook.last_modified_by),
        tags=_notebook_tag_names(notebook),
    )


def list_account_notebooks(
    account_id: str | UUID,
    *,
    search: str | None = None,
    order: str | None = None,
    tags: Iterable[str] | None = None,
    created_by_ids: Iterable[int] | None = None,
) -> list[contracts.AccountNotebook]:
    return [
        _to_account_notebook(notebook)
        for notebook in logic.list_account_notebooks(
            account_id, search=search, order=order, tags=tags, created_by_ids=created_by_ids
        )
    ]


def get_account_notebook(account_id: str | UUID, short_id: str) -> contracts.AccountNotebook | None:
    notebook = logic.get_account_notebook(account_id, short_id)
    return _to_account_notebook(notebook) if notebook is not None else None


def update_account_notebook(
    account_id: str | UUID,
    short_id: str,
    *,
    tags: Iterable[str] | None = None,
) -> contracts.AccountNotebook | None:
    notebook = logic.update_account_notebook(account_id, short_id, tags=tags)
    return _to_account_notebook(notebook) if notebook is not None else None


def delete_account_notebook(account_id: str | UUID, short_id: str) -> bool:
    return logic.delete_account_notebook(account_id, short_id)


def _to_team_account_note(link: ResourceNotebook) -> contracts.TeamAccountNote:
    # The account FK is nullable on the model; the team-notes queryset filters
    # `account__isnull=False`, so narrow for the type checker.
    assert link.account is not None
    return contracts.TeamAccountNote(
        short_id=link.notebook.short_id,
        title=link.notebook.title,
        created_at=link.notebook.created_at,
        last_modified_at=link.notebook.last_modified_at,
        account_id=link.account.id,
        account_name=link.account.name,
        created_by=_to_notebook_user(link.notebook.created_by),
        tags=_notebook_tag_names(link.notebook),
    )


def list_team_account_notes(
    team_id: int,
    *,
    account_ids: Iterable[UUID | str] | None = None,
    account_id: UUID | str | None = None,
    created_by_ids: Iterable[int] | None = None,
    search: str | None = None,
    tags: Iterable[str] | None = None,
    order: str | None = None,
    offset: int = 0,
    limit: int = 100,
) -> tuple[list[contracts.TeamAccountNote], int]:
    links, count = logic.list_team_account_notes(
        team_id,
        account_ids=account_ids,
        account_id=account_id,
        created_by_ids=created_by_ids,
        search=search,
        tags=tags,
        order=order,
        offset=offset,
        limit=limit,
    )
    return [_to_team_account_note(link) for link in links], count
