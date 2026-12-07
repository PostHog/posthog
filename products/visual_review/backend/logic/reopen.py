"""Reopening a finalized ledger-mode run, so the pull request's decisions can change without a push.

Reopen unlocks the run: it is no longer approved, and its check fails until the run is finalized
again. The approval rows the finalize wrote stay open, so a merge before the next finalize lands
the approvals from the last time the check passed. The next finalize amends those rows: it writes
them again for the changes that are still accepted and closes the rows of changes that are not.

Reopen refuses when the pull request is merged or closed, when the run is not the pull request's
newest run, and when the pull request's approvals already reached the baseline.
"""

from __future__ import annotations

from uuid import UUID

from django.db import transaction
from django.utils import timezone

import structlog

from ..db import WRITER_DB
from ..facade.enums import BaselineApprovalState, BaselineMode, DecisionChannel, ReviewDecision, RunGate
from ..models import BaselineApproval, BaselineCommit, Run
from . import baseline_approvals, comments, commit_status, errors, github_api, ledger, review_decisions, run_queries

logger = structlog.get_logger(__name__)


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
    """Refuse unless GitHub says the pull request is open, unmerged, and at the run's commit."""
    try:
        pull_request = github_api.pull_request_state(run.repo, run.pr_number or 0)
    except github_api.GITHUB_READ_REFUSED:
        pull_request = None
    if pull_request is None:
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


def _require_head_run(run: Run) -> None:
    if run_queries.is_run_stale(run) or review_decisions.head_run(run).id != run.id:
        raise _refused(
            "not_head_run", f"This run is not the newest run of PR #{run.pr_number}, so it cannot be reopened."
        )


def _require_not_landed(run: Run) -> None:
    """Refuse when the pull request's approvals already reached the baseline, because a new finalize cannot change that."""
    promoted = (
        BaselineApproval.objects.using(WRITER_DB)
        .filter(team_id=run.team_id, source_run_id=run.id, state=BaselineApprovalState.PROMOTED)
        .exists()
    )
    if (
        promoted
        or BaselineCommit.objects.using(WRITER_DB).filter(repo_id=run.repo_id, pr_number=run.pr_number).exists()
    ):
        raise _refused(
            "already_landed", f"PR #{run.pr_number} already reached the baseline, so its run cannot be reopened."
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
    _require_not_landed(run)

    now = timezone.now()
    reopened = [
        *(run.metadata or {}).get(baseline_approvals.REOPENED_METADATA_KEY, []),
        {"at": now.isoformat(), "by": user_id, "via": via.value},
    ]
    run.metadata = {**(run.metadata or {}), baseline_approvals.REOPENED_METADATA_KEY: reopened}
    run.approved = False
    run.review_decision = ReviewDecision.PENDING
    run.approved_at = None
    run.approved_by_id = None
    run.save(update_fields=["approved", "review_decision", "approved_at", "approved_by_id", "metadata"])

    commit_status.publish_for_run(run)
    run_id, team_id = run.id, run.team_id
    transaction.on_commit(lambda: _restore_review_prompt(run_id, team_id), using=WRITER_DB)
    return run


def reopen_run(run_id: UUID, user_id: int, team_id: int, via: DecisionChannel) -> Run:
    """Undo the finalize of a ledger-mode pull request's newest run, so its decisions can change again.

    The run is no longer approved, and its check fails until the run is finalized again. The
    approval rows and the decisions stay as they are. Refuses with a `DecisionRefusedError` whose
    code says why: `not_ledger_mode`, `not_status_gate`, `not_finalized`, `not_head_run`, `pr_closed`,
    `already_landed` or `github_unavailable`.
    """
    # From the writer, so a reopen right after a finalize does not read a replica that has not seen it.
    try:
        run = Run.objects.using(WRITER_DB).select_related("repo").get(id=run_id, team_id=team_id)
    except Run.DoesNotExist as e:
        raise errors.RunNotFoundError(f"Run {run_id} not found") from e
    _require_reopenable_kind(run)
    _require_open_pull_request_at_run(run)
    return _reopen(run, user_id, via)
