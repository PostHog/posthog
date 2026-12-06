"""A space's documents: its context document, what its scouts remember, and its specs."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast
from uuid import UUID

from django.db import transaction
from django.db.models import Prefetch, Q, QuerySet

from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.dataclasses import frozen
from posthog.exceptions import Conflict
from posthog.models import FileSystem, User
from posthog.models.file_system.constants import surface_q
from posthog.models.file_system.tree import FileSystemTree
from posthog.paging import Page, PageRequest

from products.notebooks.backend.facade import api as notebooks
from products.notebooks.backend.facade.content import markdown_with_title, markdown_without_title
from products.notebooks.backend.facade.contracts import (
    MarkdownNotebook,
    NotebookAccessDenied,
    NotebookCellLimitExceeded,
    NotebookContentEditNotAllowed,
    NotebookHeader,
    NotebookNotFound,
    NotebookVersionConflict,
    NotebookViewDenied,
)
from products.signals.backend.models import SignalReport, SignalScratchpad
from products.signals.backend.scout_harness.scout_naming import scout_display_name
from products.signals.backend.spaces import logic, membership
from products.signals.backend.spaces.contracts import (
    ContextConflict,
    InvalidSpecTransition,
    MemoryEntry,
    OpenSpec,
    SpaceContext,
    Spec,
    SpecChanges,
    SpecConflict,
    SpecEvidence,
    SpecProposer,
)
from products.signals.backend.spaces.models import SignalSpace, SignalSpaceSpec, SignalSpaceSpecEvidence

MAX_CONTEXT_BYTES = 100_000

_State = SignalSpaceSpec.State
_TRANSITIONS = {
    _State.PROPOSED: {_State.DRAFT, _State.DISMISSED},
    _State.DRAFT: {_State.READY, _State.DISMISSED},
    _State.READY: {_State.DRAFT, _State.BUILDING, _State.DONE},
    _State.BUILDING: {_State.READY, _State.DONE},
    _State.DISMISSED: {_State.DRAFT},
    _State.DONE: set(),
}


def _check_size(markdown: str, field: str) -> None:
    if len(markdown.encode("utf-8")) > MAX_CONTEXT_BYTES:
        raise ValidationError({field: f"The markdown is larger than {MAX_CONTEXT_BYTES} bytes."})


@contextmanager
def _document_access(*, spec: bool) -> Iterator[None]:
    try:
        yield
    except NotebookNotFound as error:
        if spec:
            raise SignalSpaceSpec.DoesNotExist from error
        raise
    except NotebookViewDenied as error:
        if spec:
            raise SignalSpaceSpec.DoesNotExist from error
        raise PermissionDenied(str(error)) from error
    except NotebookAccessDenied as error:
        raise PermissionDenied(str(error)) from error


def _actor_id(user: User | None, *, spec: bool = False) -> int | None:
    if user is None:
        return None
    # A request from no one carries an `AnonymousUser`, whose pk is None, where its type says `User`.
    actor_id = cast(int | None, user.pk)
    if actor_id is None:
        if spec:
            raise SignalSpaceSpec.DoesNotExist
        raise PermissionDenied()
    return actor_id


def _lock_space(space: SignalSpace) -> SignalSpace:
    """Load the collection separately so its path reflects any rename we waited for."""
    return (
        SignalSpace.live(space.team_id)
        .select_for_update(no_key=True, of=("self",))
        .select_related(None)
        .get(pk=space.pk)
    )


def _context_document(space: SignalSpace, user_id: int | None, *, for_write: bool) -> MarkdownNotebook:
    """A read can re-create a missing context notebook from the template."""
    if space.context_notebook_id:
        document = notebooks.get_markdown_notebook(space.team_id, space.context_notebook_id, user_id=user_id)
        if document is not None:
            return document

    with transaction.atomic():
        current = _lock_space(space)
        if current.context_notebook_id:
            document = notebooks.get_markdown_notebook(current.team_id, current.context_notebook_id, user_id=user_id)
            if document is not None:
                return document
        creator_id = user_id if for_write else None
        title = f"{logic.space_name(current)} context"[:256]
        notebook = notebooks.create_markdown_notebook_in_folder(
            current.team_id,
            title=title,
            markdown=markdown_with_title(title, logic.CONTEXT_TEMPLATE),
            folder=current.collection.path,
            user_id=creator_id,
            created_by_id=creator_id,
            replaces_notebook_id=current.context_notebook_id,
        )
        current.context_notebook_id = notebook.id
        current.save(update_fields=["context_notebook", "updated_at"])
        document = notebooks.get_markdown_notebook(current.team_id, notebook.id, user_id=user_id)
        assert document is not None
        return document


def _describe_context(document: MarkdownNotebook) -> SpaceContext:
    return SpaceContext(
        notebook_short_id=document.short_id,
        markdown=markdown_without_title(document.title, document.markdown),
        version=document.version,
        updated_at=document.last_modified_at,
        updated_by=User.objects.get(pk=document.last_modified_by_id)
        if document.last_modified_by_id is not None
        else None,
    )


@_document_access(spec=False)
def get_context(space: SignalSpace, *, reader: User | None) -> SpaceContext:
    """Read the context and its version, creating a notebook from the template if needed."""
    return _describe_context(_context_document(space, _actor_id(reader), for_write=False))


def _replace_markdown(
    team_id: int,
    notebook_id: UUID,
    markdown: str,
    base_version: int,
    user_id: int | None,
    field: str,
    *,
    title: str | None = None,
) -> MarkdownNotebook:
    try:
        return notebooks.replace_notebook_markdown(
            team_id,
            notebook_id,
            markdown=markdown if title is None else markdown_with_title(title, markdown),
            prepend_current_title=title is None,
            base_version=base_version,
            user_id=user_id,
        )
    except (NotebookCellLimitExceeded, NotebookContentEditNotAllowed) as error:
        raise ValidationError({field: str(error)}) from error


@_document_access(spec=False)
def replace_context(space: SignalSpace, *, markdown: str, base_version: int, user: User | None) -> SpaceContext:
    """Replace the context document. Raises `ContextConflict` when it changed after `base_version`."""
    user_id = _actor_id(user)
    _check_size(markdown, "markdown")
    notebook_id = _context_document(space, user_id, for_write=True).id
    try:
        return _describe_context(
            _replace_markdown(space.team_id, notebook_id, markdown, base_version, user_id, "markdown")
        )
    except NotebookVersionConflict as error:
        raise ContextConflict(error.current_version) from error


def list_memory(space: SignalSpace, page: PageRequest, *, reader: User | None) -> Page[MemoryEntry]:
    """The scratchpad entries that runs of the space's scouts wrote, newest first."""
    _actor_id(reader)
    entries = SignalScratchpad.objects.for_team(space.team_id).filter(created_by_run__scout_config__space=space)
    rows = entries.order_by("-updated_at", "-pk").values_list(
        "key",
        "content",
        "updated_at",
        "created_by_run__scout_config__skill_name",
        "created_by_run__scout_config__display_name",
    )
    return Page(
        count=entries.count(),
        results=[
            MemoryEntry(
                key=key,
                content=content,
                updated_at=updated_at,
                kind="learned" if key.startswith("learned:") else "other",
                scout_name=scout_display_name(skill_name=skill_name, display_name=display_name),
            )
            for key, content, updated_at, skill_name, display_name in rows[page.offset : page.offset + page.limit]
        ],
    )


def _specs(space: SignalSpace) -> QuerySet[SignalSpaceSpec]:
    return SignalSpaceSpec.objects.for_team(space.team_id).filter(space=space)


def _with_details(rows: QuerySet[SignalSpaceSpec], team_id: int, report_team_id: int) -> QuerySet[SignalSpaceSpec]:
    # A space spans the project's environments, but a reader acts on one environment's reports.
    evidence = (
        SignalSpaceSpecEvidence.objects.for_team(team_id)
        .filter(report__team_id=report_team_id)
        .exclude(report__status=SignalReport.Status.DELETED)
        .select_related("report")
        .only("spec_id", "report_id", "report__title", "report__status")
        .order_by("created_at", "id")
    )
    return rows.select_related("owner", "created_by").prefetch_related(Prefetch("evidence", queryset=evidence))


def _describe_spec(row: SignalSpaceSpec, notebook: NotebookHeader, *, markdown: str | None = None) -> Spec:
    creator = row.created_by
    return Spec(
        id=row.id,
        title=notebook.title or "Untitled",
        state=row.state,
        owner=row.owner,
        proposed_by=SpecProposer(kind="scout", name=row.proposed_by_scout)
        if row.proposed_by_scout is not None
        else SpecProposer(kind="person", name=(creator.get_full_name() or creator.email) if creator else "Unknown"),
        evidence=[
            SpecEvidence(report_id=item.report_id, title=item.report.title, status=item.report.status)
            for item in row.evidence.all()
        ],
        notebook_short_id=notebook.short_id,
        body_version=notebook.version,
        created_at=row.created_at,
        updated_at=row.updated_at,
        body_markdown=markdown,
    )


def list_specs(
    space: SignalSpace, page: PageRequest, *, state: str | None = None, reader: User | None, report_team_id: int
) -> Page[Spec]:
    """The space's specs without their bodies, newest first, narrowed to one state when given.

    The evidence of each spec holds only the reports of team `report_team_id`.
    """
    user_id = _actor_id(reader)
    rows = _specs(space)
    if state is not None:
        rows = rows.filter(state=state)
    notebook_ids = list(rows.values_list("notebook_id", flat=True))
    headers = notebooks.live_notebook_headers(space.team_id, notebook_ids, user_id=user_id)
    visible = _with_details(rows.filter(notebook_id__in=headers), space.team_id, report_team_id).order_by(
        "-created_at", "-pk"
    )
    return Page(
        count=len(headers),
        results=[
            _describe_spec(row, headers[row.notebook_id]) for row in visible[page.offset : page.offset + page.limit]
        ],
    )


def list_open_specs(space: SignalSpace) -> list[OpenSpec]:
    """The space's open specs, newest first, in one query. A spec whose notebook is in the trash is left out.

    Checks no notebook access, because the caller is a scout's run, which acts as no person.
    """
    # `objects.for_team` would spend a query resolving the canonical team, which owns the space already.
    rows = (
        SignalSpaceSpec.all_teams.filter(space_id=space.pk, state__in=logic.OPEN_SPEC_STATES, notebook__deleted=False)
        .order_by("-created_at", "-pk")
        .values_list("id", "notebook__title", "state")
    )
    return [OpenSpec(id=spec_id, title=title or "Untitled", state=state) for spec_id, title, state in rows]


@_document_access(spec=True)
def get_spec(space: SignalSpace, spec_id: UUID, *, reader: User | None, report_team_id: int) -> Spec:
    """One spec with its body, and the evidence that cites reports of team `report_team_id`.

    Raises `SignalSpaceSpec.DoesNotExist`.
    """
    user_id = _actor_id(reader, spec=True)
    row = _with_details(_specs(space), space.team_id, report_team_id).get(pk=spec_id)
    notebook = notebooks.get_markdown_notebook(space.team_id, row.notebook_id, user_id=user_id)
    if notebook is None:
        raise SignalSpaceSpec.DoesNotExist
    return _describe_spec(row, notebook, markdown=markdown_without_title(notebook.title, notebook.markdown))


def _check_owner(space: SignalSpace, owner_id: int | None) -> None:
    if owner_id is not None and not space.team.all_users_with_access().filter(pk=owner_id).exists():
        raise ValidationError({"owner_id": "Choose someone with access to this project."})


def _replace_evidence(spec: SignalSpaceSpec, report_ids: list[UUID], report_team_id: int) -> None:
    """Replace the spec's evidence from team `report_team_id`. The evidence from other environments stays."""
    ids = set(report_ids)
    evidence = SignalSpaceSpecEvidence.objects.for_team(spec.team_id).filter(spec=spec)
    if len(ids) + evidence.exclude(report__team_id=report_team_id).count() > SignalSpaceSpec.MAX_EVIDENCE:
        raise ValidationError(
            {"evidence_report_ids": f"A spec can cite at most {SignalSpaceSpec.MAX_EVIDENCE} reports."}
        )
    # Evidence rows before reports, the order in which the cascade of a report delete takes them.
    evidence.filter(report__team_id=report_team_id).delete()
    reports = SignalReport.objects.filter(team_id=report_team_id, pk__in=ids).exclude(
        status=SignalReport.Status.DELETED
    )
    # The foreign key checks at commit lock the reports in insert order. Locked here first in id order, they
    # cannot cross a merge that holds some of them FOR UPDATE. The lock also keeps a report until commit.
    if membership.lock_key_share(SignalReport, list(reports.values_list("pk", flat=True))) != ids:
        raise ValidationError({"evidence_report_ids": "Choose reports that exist in this project."})
    SignalSpaceSpecEvidence.all_teams.bulk_create(
        [
            SignalSpaceSpecEvidence(team_id=spec.team_id, spec=spec, report_id=report_id)
            for report_id in dict.fromkeys(report_ids)
        ]
    )


@_document_access(spec=True)
@transaction.atomic
def create_spec(
    space: SignalSpace,
    *,
    title: str,
    body_markdown: str,
    evidence_report_ids: list[UUID],
    report_team_id: int,
    owner_id: int | None = None,
    created_by: User | None,
    proposed_by_scout: str | None = None,
) -> Spec:
    """Create a spec and its notebook. A scout's spec starts as proposed, and a person's as a draft."""
    user_id = _actor_id(created_by)
    _check_size(body_markdown, "body_markdown")
    _check_owner(space, owner_id)
    current = _lock_space(space)
    folder = f"{current.collection.path}/Specs"
    tree = FileSystemTree(team=current.team)
    try:
        tree.reject_folder_at(folder)
    except Conflict as error:
        if error.get_codes() != "folder_exists":
            raise
    else:
        FileSystem.objects.create(
            team=current.team,
            path=folder,
            depth=2,
            type="folder",
            shortcut=False,
            created_by=created_by,
            surface=tree.surface,
        )
    try:
        notebook = notebooks.create_markdown_notebook_in_folder(
            current.team_id,
            title=title,
            markdown=markdown_with_title(title, body_markdown),
            folder=folder,
            user_id=user_id,
            created_by_id=user_id,
        )
    except NotebookCellLimitExceeded as error:
        raise ValidationError({"body_markdown": str(error)}) from error
    spec = SignalSpaceSpec.all_teams.create(
        space=current,
        team=current.team,
        notebook_id=notebook.id,
        state=_State.PROPOSED if proposed_by_scout is not None else _State.DRAFT,
        proposed_by_scout=proposed_by_scout,
        created_by=created_by,
        owner_id=owner_id,
    )
    _replace_evidence(spec, evidence_report_ids, report_team_id)
    return get_spec(current, spec.id, reader=created_by, report_team_id=report_team_id)


def _lock_spec(
    space: SignalSpace, spec_id: UUID, *, user_id: int | None, lock_files: bool
) -> tuple[SignalSpaceSpec, bool]:
    rows = _specs(space).filter(pk=spec_id)
    notebook_id = rows.values_list("notebook_id", flat=True).get()
    # Every notebook save locks the notebook row before its file row, so this write does too.
    live = notebooks.lock_notebook_for_edit(space.team_id, notebook_id, user_id=user_id)
    if lock_files:
        tree = FileSystemTree(team=space.team)
        # Read under the notebook lock, so a notebook moved to the trash meanwhile has no file rows to lock.
        refs = notebooks.live_notebook_short_ids(space.team_id, [notebook_id])
        tree.lock_file_rows(
            Q(surface_q(tree.surface), team_id=space.team_id, type="notebook", ref__in=refs.values()), without_meta=True
        )
    return rows.select_for_update().get(), live


def _move_state(row: SignalSpaceSpec, state: str | None) -> None:
    if state is None:
        return
    if state not in _TRANSITIONS[_State(row.state)]:
        raise InvalidSpecTransition(row.state, state)
    row.state = state


@frozen
class _NotebookEdit:
    """What an update writes to a spec's notebook. A None `body` writes no body, and a None `title` renames nothing."""

    body: str | None
    base_version: int | None
    title: str | None


def _notebook_edit(
    space: SignalSpace, row: SignalSpaceSpec, changes: SpecChanges, user_id: int | None
) -> _NotebookEdit:
    body = changes.body_markdown
    base_version = changes.base_version
    title = changes.title
    if title is not None:
        notebook = notebooks.get_markdown_notebook(space.team_id, row.notebook_id, user_id=user_id)
        if notebook is None:
            raise SignalSpaceSpec.DoesNotExist
        if title == notebook.title:
            title = None
        elif body is None:
            body = markdown_without_title(notebook.title, notebook.markdown)
            base_version = notebook.version
    return _NotebookEdit(body=body, base_version=base_version, title=title)


def _write_notebook(space: SignalSpace, row: SignalSpaceSpec, edit: _NotebookEdit, user_id: int | None) -> None:
    if edit.body is not None:
        _check_size(edit.body, "body_markdown")
        if edit.base_version is None:
            raise ValidationError({"base_version": "Send the body version you read with a new body."})
        try:
            _replace_markdown(
                space.team_id,
                row.notebook_id,
                edit.body,
                edit.base_version,
                user_id,
                "body_markdown",
                title=edit.title,
            )
        except NotebookVersionConflict as error:
            raise SpecConflict(error.current_version) from error
    if edit.title is not None:
        notebooks.rename_notebook(space.team_id, row.notebook_id, title=edit.title, user_id=user_id)


@_document_access(spec=True)
@transaction.atomic
def update_spec(
    space: SignalSpace,
    spec_id: UUID,
    changes: SpecChanges,
    *,
    report_team_id: int,
    user: User | None,
) -> Spec:
    """Apply `changes` to a spec.

    Raises `SignalSpaceSpec.DoesNotExist`, `SpecConflict` when the body changed after
    `changes.base_version`, and `InvalidSpecTransition` when the state move is not allowed.
    """
    user_id = _actor_id(user, spec=True)
    row, live = _lock_spec(space, spec_id, user_id=user_id, lock_files=changes.title is not None)
    if not live:
        raise SignalSpaceSpec.DoesNotExist
    _move_state(row, changes.state)
    if changes.clear_owner or changes.owner_id is not None:
        row.owner_id = None if changes.clear_owner else changes.owner_id
        _check_owner(space, row.owner_id)
    if changes.evidence_report_ids is not None:
        _replace_evidence(row, changes.evidence_report_ids, report_team_id)
    _write_notebook(space, row, _notebook_edit(space, row, changes, user_id), user_id)
    row.save(update_fields=["state", "owner", "updated_at"])
    return get_spec(space, spec_id, reader=user, report_team_id=report_team_id)


@_document_access(spec=True)
@transaction.atomic
def delete_spec(space: SignalSpace, spec_id: UUID, *, user: User | None) -> None:
    """Delete a spec and its notebook. Raises `SignalSpaceSpec.DoesNotExist`."""
    user_id = _actor_id(user, spec=True)
    row, live = _lock_spec(space, spec_id, user_id=user_id, lock_files=True)
    if live:
        notebooks.delete_notebook(space.team_id, row.notebook_id, user_id=user_id)
    row.delete()
