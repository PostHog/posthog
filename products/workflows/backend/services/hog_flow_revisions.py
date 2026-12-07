from datetime import datetime
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from posthog.paging import Page, PageRequest
from posthog.queryset_paging import select_page

from products.workflows.backend.facade.contracts import (
    BroadcastLocked,
    WorkflowDraftChanged,
    WorkflowDraftExists,
    WorkflowRevision,
    WorkflowRevisionNotFound,
    WorkflowRevisionSummary,
    WorkflowWriteResult,
)
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_revision import HogFlowRevision
from products.workflows.backend.services.batch_jobs import broadcast_is_locked
from products.workflows.backend.services.broadcast_shape import require_broadcast_shape
from products.workflows.backend.services.hog_flow_content import snapshot_flow_content
from products.workflows.backend.services.hog_flow_writes import field_values
from products.workflows.backend.services.transactional_steps import require_transactional_steps_allowed
from products.workflows.backend.services.workflow_proposals import unstage_proposals_for_flow


def list_revisions(hog_flow_id: UUID, page: PageRequest) -> Page[WorkflowRevisionSummary]:
    # Content is fetched per version via get_revision, so the list stays light.
    revisions = (
        HogFlowRevision.objects.filter(hog_flow_id=hog_flow_id)
        .order_by("-version")
        .select_related("created_by")
        .defer("content")
    )
    return select_page(revisions, page).map(
        lambda r: WorkflowRevisionSummary(version=r.version, created_at=r.created_at, created_by=r.created_by)
    )


def get_revision(*, hog_flow_id: UUID, version: int) -> WorkflowRevision | None:
    revision = HogFlowRevision.objects.filter(hog_flow_id=hog_flow_id, version=version).first()
    if revision is None:
        return None
    return WorkflowRevision(
        version=revision.version,
        created_at=revision.created_at,
        created_by=revision.created_by,
        content=revision.content,
    )


def restore_revision(
    *, hog_flow_id: UUID, version: int, overwrite: bool, expected_draft_updated_at: datetime | None
) -> WorkflowWriteResult:
    with transaction.atomic():
        # nosemgrep: idor-lookup-without-team (re-fetch of already-authorized instance, locked for update)
        locked = HogFlow.objects.select_for_update().get(pk=hog_flow_id)
        if broadcast_is_locked(locked):
            raise BroadcastLocked()
        previous = field_values(locked)
        try:
            revision = HogFlowRevision.objects.get(hog_flow_id=locked.pk, version=version)
        except HogFlowRevision.DoesNotExist:
            raise WorkflowRevisionNotFound()
        if locked.draft and not overwrite:
            raise WorkflowDraftExists()
        # Overwrite fencing: the client confirms against the draft stamp it saw. A draft staged
        # or edited between the confirmation dialog and this call carries a different stamp, and
        # overwriting it would lose unpublished content that no revision snapshots.
        if (
            locked.draft
            and expected_draft_updated_at is not None
            and locked.draft_updated_at != expected_draft_updated_at
        ):
            raise WorkflowDraftChanged()
        restored = dict(revision.content)
        draft_base = {**snapshot_flow_content(locked), **(locked.draft or {})}
        require_transactional_steps_allowed(
            origin_product=locked.origin_product,
            actions=restored.get("actions"),
            stored=[locked.actions, (locked.draft or {}).get("actions")],
        )
        require_broadcast_shape(
            team_id=locked.team_id,
            origin_product=locked.origin_product,
            actions=restored.get("actions"),
            edges=restored.get("edges"),
            previous=(draft_base.get("actions"), draft_base.get("edges")),
        )
        locked.draft = restored
        locked.draft_updated_at = timezone.now()
        unstage_proposals_for_flow(locked)
        # Revision snapshots carry no secrets (they're stripped before snapshotting), so the
        # restored draft re-attaches from the live encrypted_inputs on the follow-up publish.
        # Clear any stale draft secrets from a prior draft so they can't bleed into this one.
        locked.draft_encrypted_inputs = None
        locked.save(update_fields=["draft", "draft_updated_at", "draft_encrypted_inputs"])
    return WorkflowWriteResult(previous=previous, current=field_values(locked))
