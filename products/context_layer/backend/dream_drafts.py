"""A dream run's staged wiki edits.

A dream reads and edits the wiki only through MCP tools. Its edits stay in a
per-run draft that its own reads see, and land together as the night's dream
merge commit when the run publishes.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from django.db.models import Count, F, Func, IntegerField, Q, Sum
from django.utils import timezone

from products.context_layer.backend import dreams, pages, repo_lint, store
from products.context_layer.backend.models import DreamDraftPage


def _draft(organization_id: uuid.UUID | str, task_id: uuid.UUID) -> dict[str, DreamDraftPage]:
    return {page.path: page for page in DreamDraftPage.objects.filter(organization_id=organization_id, task_id=task_id)}


def list_paths(organization_id: uuid.UUID | str, task_id: uuid.UUID, *, search: str | None = None) -> pages.WikiTree:
    staged = {path: page.content for path, page in _draft(organization_id, task_id).items()}
    if search:
        head_sha, published = pages.get_page_contents(organization_id)
        needle = search.casefold()
        paths = {
            path
            for path, content in {**published, **staged}.items()
            if content is not None and (needle in path.casefold() or needle in content.casefold())
        }
        return pages.WikiTree(head_sha=head_sha, paths=sorted(paths))
    tree = pages.get_tree(organization_id)
    paths = {path for path in {*tree.paths, *staged} if staged.get(path, "") is not None}
    return pages.WikiTree(head_sha=tree.head_sha, paths=sorted(paths))


def read_page(organization_id: uuid.UUID | str, task_id: uuid.UUID, path: str) -> pages.WikiPage:
    if path.strip().lstrip("/") == pages.ROOT_INDEX_PATH:
        return pages.get_root_index(organization_id)
    path = pages.normalize_page_path(path)
    staged = DreamDraftPage.objects.filter(organization_id=organization_id, task_id=task_id, path=path).first()
    if staged is None:
        return pages.get_page(organization_id, path)
    if staged.content is None:
        raise pages.PageNotFoundError(f"{path} is staged for deletion")
    # The base head, not the current one, so a write of this read keeps the head the run first read.
    return pages.WikiPage(path=path, content=staged.content, head_sha=staged.base_head, updated_at=staged.updated_at)


def _assert_may_stage(organization_id: uuid.UUID | str, path: str, *, deleting: bool) -> None:
    if deleting:
        status = "D"
    else:
        status = "M" if path in pages.get_tree(organization_id).paths else "A"
    if not store._dream_may_edit(path, status=status):
        raise pages.InvalidPagePathError(
            f"a dream cannot {'delete' if deleting else 'write'} {path}; it may edit sourced pages under org/, "
            "areas/, and decisions/, and existing project overview, Space, and Slack channel pages"
        )


def _assert_draft_fits(organization_id: uuid.UUID | str, task_id: uuid.UUID, path: str, content: str | None) -> None:
    """Bound the draft by the wiki's own limits, so a runaway dream cannot grow it before publish refuses it."""
    others = DreamDraftPage.objects.filter(organization_id=organization_id, task_id=task_id).exclude(path=path)
    totals = others.aggregate(
        pages=Count("id"), size=Sum(Func(F("content"), function="octet_length", output_field=IntegerField()))
    )
    if totals["pages"] + 1 > repo_lint.MAX_FILE_COUNT:
        raise pages.InvalidPagePathError(f"a dream can stage at most {repo_lint.MAX_FILE_COUNT} pages")
    size = (totals["size"] or 0) + len((content or "").encode("utf-8"))
    if size > repo_lint.MAX_TOTAL_BYTES:
        raise pages.InvalidPagePathError(
            f"the staged pages exceed the {repo_lint.MAX_TOTAL_BYTES // 1_000_000} MB wiki size limit"
        )


def stage_page(
    organization_id: uuid.UUID | str, task_id: uuid.UUID, *, path: str, content: str | None, base_head: str
) -> None:
    """Stage a page write, or a deletion when `content` is None, for the run's next publish."""
    path = pages.normalize_page_path(path)
    _assert_may_stage(organization_id, path, deleting=content is None)
    if content is not None and len(content.encode("utf-8")) > pages.PAGE_MAX_BYTES:
        raise pages.InvalidPagePathError(f"page content exceeds the {pages.PAGE_MAX_BYTES // 1_000_000} MB limit")
    _assert_draft_fits(organization_id, task_id, path, content)
    # The first base head stays: the landing compares it with the current head to catch a newer edit.
    staged, created = DreamDraftPage.objects.get_or_create(
        organization_id=organization_id,
        task_id=task_id,
        path=path,
        defaults={"content": content, "base_head": base_head},
    )
    if not created:
        staged.content = content
        staged.save(update_fields=["content", "updated_at"])


def _apply(root: Path, draft: dict[str, DreamDraftPage]) -> None:
    for path, staged in draft.items():
        target = root / path
        if staged.content is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(staged.content, encoding="utf-8")


def get_draft_health_report(organization_id: uuid.UUID | str, task_id: uuid.UUID) -> pages.WikiHealthReport:
    """The lint report and structure errors of the current head with the draft applied."""
    draft = _draft(organization_id, task_id)
    with store.checkout_repo(organization_id) as checkout:
        _apply(checkout.path, draft)
        findings = [
            pages.WikiHealthFinding(category="lint", path="", message=error)
            for error in repo_lint.lint_repo(checkout.path, pin_scripts=False)
        ]
        for raw in repo_lint.report_repo(checkout.path):
            category, path, message = raw.split(": ", 2)
            findings.append(pages.WikiHealthFinding(category=category, path=path, message=message))
        return pages.WikiHealthReport(head_sha=checkout.head_sha, findings=findings)


def publish(
    organization_id: uuid.UUID | str, task_id: uuid.UUID, *, summary: str | None, task_run_id: uuid.UUID
) -> str:
    """Land the draft as tonight's dream merge commit and clear it. A failed landing keeps the draft."""
    draft = _draft(organization_id, task_id)
    try:
        head_sha = store.land_dream_draft(
            organization_id,
            [
                store.DreamDraftChange(path=path, content=staged.content, base_head=staged.base_head)
                for path, staged in sorted(draft.items())
            ],
            branch=f"dream/{timezone.now().date().isoformat()}",
            summary=summary,
            task_run_id=task_run_id,
        )
    except store.StaleDreamPagesError as error:
        # Dropping the stale rows lets the next read return the published page and its head to restage against.
        DreamDraftPage.objects.filter(organization_id=organization_id, task_id=task_id, path__in=error.paths).delete()
        raise
    # An edit staged while the landing ran is not in it, so only rows unchanged since the snapshot are cleared.
    landed = Q()
    for staged in draft.values():
        landed |= Q(pk=staged.pk, updated_at=staged.updated_at)
    if draft:
        DreamDraftPage.objects.filter(landed, organization_id=organization_id).delete()
    return head_sha


def discard_drafts(organization_id: uuid.UUID | str) -> None:
    """Drop drafts earlier runs never published, keeping the running dream's in case a dispatch races it."""
    drafts = DreamDraftPage.objects.filter(organization_id=organization_id)
    running = dreams.get_active_dream_task_id(organization_id)
    if running is not None:
        drafts = drafts.exclude(task_id=running)
    drafts.delete()
