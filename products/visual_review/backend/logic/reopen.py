"""Reopening a finalized ledger-mode run, so the pull request's decisions can change without a push.

Reopen takes back what a finalize wrote: the run's approval rows close, and the run needs a finalize
again. The decisions stay as they are, so a finalize right after a reopen records the same change.
Reopen refuses wherever the approval rows may already be on their way into the baseline: a merged
or closed pull request, a merge-queue test of it, or a ledger entry for it. Before it reads the pull
request for the last time, it sets the run's check to failing, so the pull request cannot merge while
the reopen runs. A reopen that refuses after that publishes the run's real status again.

A reopened run whose only accepted changes are on quarantined snapshots passes its check without a
finalize, because quarantined snapshots do not gate the run. Its approval rows stay closed, so those
pictures do not reach the baseline until the run is finalized again.
"""

from __future__ import annotations

from uuid import UUID

from django.db import transaction
from django.utils import timezone

import structlog

from ..db import WRITER_DB
from ..facade.enums import (
    BaselineApprovalState,
    BaselineMode,
    DecisionChannel,
    ReviewDecision,
    RunGate,
    RunPurpose,
    RunStatus,
)
from ..models import BaselineApproval, BaselineCommit, Run
from . import baseline_approvals, comments, commit_status, errors, github_api, ledger, review_decisions, run_queries

logger = structlog.get_logger(__name__)

METADATA_KEY = "reopened"

FENCE_DESCRIPTION = "Reopening this run. The check updates when the reopen is done"


def _refused(code: str, detail: str, *, conflict: bool = True) -> errors.DecisionRefusedError:
    return errors.DecisionRefusedError(
        [errors.DecisionRefusal(identifier="", code=code, detail=detail, conflict=conflict)]
    )


def _short_sha(commit_sha: str) -> str:
    return commit_sha[:7]


def _require_reopenable_kind(run: Run) -> None:
    """Refuse a run that reopen does not apply to. Reads only the run, so it runs before and inside the transaction."""
    if not review_decisions.decides_by_pull_request(run):
        raise _refused(
            "not_ledger_mode",
            "Only a finalized review run of a pull request in a ledger-mode repo can be reopened.",
            conflict=False,
        )
    if run.gate != RunGate.COMMIT_STATUS or not commit_status.publishes_by_commit(run.repo):
        raise _refused(
            "not_status_gate",
            "This run passes its check through a CI job that already finished, so reopening it cannot "
            "make the check wait again. Push a new commit to change a decision.",
            conflict=False,
        )
    if not run.approved:
        raise _refused("not_finalized", "This run is not finalized, so there is nothing to reopen.")


def _require_open_pull_request_at_run(run: Run) -> None:
    """Refuse unless GitHub says the pull request is open, unmerged, at the run's commit, and not in the merge queue."""
    try:
        pull_request = github_api.pull_request_state(run.repo, run.pr_number or 0)
        queue_heads = github_api.merge_queue_branch_heads(run.repo) if pull_request is not None else None
    except github_api.GITHUB_READ_REFUSED:
        pull_request, queue_heads = None, None
    if pull_request is None or queue_heads is None:
        raise _refused(
            "github_unavailable",
            "GitHub did not answer, so the pull request's state is unknown. Try again in a minute.",
        )
    if pull_request.state != "open" or pull_request.merged:
        raise _refused("pr_closed", f"PR #{run.pr_number} is merged or closed, so its run cannot be reopened.")
    if pull_request.head_sha != run.commit_sha:
        raise _refused(
            "not_head_run",
            f"PR #{run.pr_number} has new commits since {_short_sha(run.commit_sha)}. Review the newest run instead.",
        )
    if any(head.pr_number == run.pr_number for head in queue_heads):
        raise _refused(
            "in_merge_queue",
            f"PR #{run.pr_number} is in the merge queue. Take it out of the queue, then reopen the run.",
        )


def _require_head_run(run: Run) -> None:
    if run_queries.is_run_stale(run) or review_decisions.head_run(run).id != run.id:
        raise _refused(
            "not_head_run", f"This run is not the newest run of PR #{run.pr_number}, so it cannot be reopened."
        )


def _require_rows_not_landing(run: Run, rows: list[BaselineApproval]) -> None:
    """Refuse when an approval row of the run closed, or when the baseline or a queue test may already hold it."""
    if any(row.state == BaselineApprovalState.PROMOTED for row in rows) or (
        BaselineCommit.objects.using(WRITER_DB).filter(repo_id=run.repo_id, pr_number=run.pr_number).exists()
    ):
        raise _refused(
            "already_landed", f"PR #{run.pr_number} already reached the baseline, so its run cannot be reopened."
        )
    if any(row.state != BaselineApprovalState.OPEN for row in rows):
        raise _refused(
            "approvals_closed",
            "Some approvals of this run were already closed, so reopening it cannot take them back. "
            "Push a new commit to change a decision.",
        )
    if not rows:
        return
    queue_runs = (
        Run.objects.using(WRITER_DB)
        .filter(
            team_id=run.team_id,
            repo_id=run.repo_id,
            run_type=run.run_type,
            purpose=RunPurpose.OBSERVE,
            metadata__baseline__candidate_approval_ids__has_any_keys=[str(row.id) for row in rows],
        )
        .exclude(status=RunStatus.FAILED)
    )
    if queue_runs.exists():
        raise _refused(
            "in_merge_queue",
            f"A merge-queue run already tested PR #{run.pr_number} with these approvals, so reopening it "
            "could drop them from the merge. Push a new commit to change a decision.",
        )


def _restore_review_prompt(run_id: UUID, team_id: int) -> None:
    try:
        comments.restore_review_prompt_for_run(run_id, team_id=team_id)
    except Exception:
        logger.warning("visual_review.reopen_prompt_restore_failed", run_id=str(run_id), exc_info=True)


@transaction.atomic(using=WRITER_DB)
def _reopen(unlocked: Run, user_id: int, via: DecisionChannel) -> Run:
    # The same lock order as finalize: ledger, pull request, run row.
    ledger.lock_ledger(unlocked.repo_id)
    review_decisions.lock_pull_request(unlocked.repo_id, unlocked.run_type, unlocked.pr_number or 0)
    run = run_queries._get_run_for_update(unlocked.id, team_id=unlocked.team_id)
    if run.repo.baseline_mode != BaselineMode.LEDGER:
        raise errors.BaselineModeChangedError("The repo's baseline mode changed during the reopen. Try again.")
    _require_reopenable_kind(run)
    _require_head_run(run)
    # Rows an earlier reopen of this run closed are history; the rows to take back are the ones since.
    rows = list(
        BaselineApproval.objects.using(WRITER_DB)
        .filter(team_id=run.team_id, source_run_id=run.id)
        .exclude(state=BaselineApprovalState.SUPERSEDED, detail=baseline_approvals.DETAIL_REOPENED)
    )
    _require_rows_not_landing(run, rows)

    now = timezone.now()
    BaselineApproval.objects.using(WRITER_DB).filter(team_id=run.team_id, id__in=[row.id for row in rows]).update(
        state=BaselineApprovalState.SUPERSEDED,
        detail=baseline_approvals.DETAIL_REOPENED,
        resolved_at=now,
        updated_at=now,
    )
    reopened = [*(run.metadata or {}).get(METADATA_KEY, []), {"at": now.isoformat(), "by": user_id, "via": via.value}]
    run.metadata = {**(run.metadata or {}), METADATA_KEY: reopened}
    run.approved = False
    run.review_decision = ReviewDecision.PENDING
    run.approved_at = None
    run.approved_by_id = None
    run.save(update_fields=["approved", "review_decision", "approved_at", "approved_by_id", "metadata"])

    commit_status.publish_for_run(run)
    commit_status.publish_after_approvals_close(run.repo, rows)
    run_id, team_id = run.id, run.team_id
    transaction.on_commit(lambda: _restore_review_prompt(run_id, team_id), using=WRITER_DB)
    return run


def reopen_run(run_id: UUID, user_id: int, team_id: int, via: DecisionChannel) -> Run:
    """Undo the finalize of a ledger-mode pull request's newest run, so its decisions can change again.

    The run's approval rows close as superseded, the run is no longer approved, and its check waits
    for a finalize again. Decisions are not changed. Refuses with a `DecisionRefusedError` whose code
    says why: `not_ledger_mode`, `not_status_gate`, `not_finalized`, `not_head_run`, `pr_closed`,
    `in_merge_queue`, `already_landed`, `approvals_closed` or `github_unavailable`.
    """
    run = run_queries.get_run(run_id, team_id=team_id)
    _require_reopenable_kind(run)
    _require_open_pull_request_at_run(run)
    # A merge between the read above and the commit below would land without the approvals this
    # reopen closes. The failing check stops a merge from here on, and the read after it confirms
    # that none started before it.
    if not commit_status.post_blocking_status(run, FENCE_DESCRIPTION):
        raise _refused(
            "github_unavailable",
            "GitHub did not accept the check that holds the pull request during the reopen. Try again in a minute.",
        )
    try:
        _require_open_pull_request_at_run(run)
        return _reopen(run, user_id, via)
    except Exception:
        commit_status.publish(run.repo, run.commit_sha, run.run_type)
        raise
