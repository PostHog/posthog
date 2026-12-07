"""The commit status of a commit and run type when the repo's commit status gate is on, as ledger mode needs.

The status is the verdict of the newest run of the commit and run type, read from the database
when it is posted. Whatever triggers a publish, it posts that verdict, so a late finish of an older
run cannot overwrite a newer one. A publish reads again after each post and posts again when the
newest run or its verdict changed in between, so two actions at the same moment end on the newer
verdict without a lock around a GitHub request.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from enum import StrEnum

from django.conf import settings
from django.db import transaction

import structlog

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority

from ..db import WRITER_DB
from ..facade.contracts import NoRunNeededInput
from ..facade.enums import BaselineMode, NoRunNeededOutcome, RunPurpose, RunStatus
from ..models import BaselineApproval, Repo, Run
from . import (
    app_urls,
    baseline_approvals,
    baseline_record,
    baselines,
    ci_status,
    comment_markdown,
    errors,
    gating,
    github_api,
    ledger_recheck,
    review_decisions,
)

logger = structlog.get_logger(__name__)

# Posts per publish before the retry task takes over a verdict that keeps changing.
MAX_ROUNDS = 3

NO_RUN_NEEDED_DESCRIPTION = "No visual run needed"
NO_SETUP_CHECK_DESCRIPTION = "No setup check given"
NO_REPORT_CHECK_DESCRIPTION = "No report check given"
NO_RUN_NEEDED_FOR_COMMIT_DESCRIPTION = "No visual run needed for this commit"
RUN_GONE_DESCRIPTION = "Re-run Visual Review: the run for this commit is gone"
NO_RUN_NOT_REPORTED_DESCRIPTION = "Re-run Visual Review: CI did not report that this commit needs no run"
CLAMPED_CHANGES_DESCRIPTION = "Merge master, then re-run Visual Review: this branch is older than the baseline history"
# The state of a recheck verdict that posts nothing on the head.
NO_STATUS_STATE = "skipped"


def gate_context(run_type: str) -> str:
    """The context the ruleset requires. Only this publisher posts it, and only with ledger verdicts.

    It differs from the context of the publisher for a repo with the gate off, which posts the
    baseline file's verdict. So a pass from that publisher, left on a commit from before the switch,
    cannot satisfy the required check. A run the baseline file classified gets the ledger recheck
    here in every mode, because the ruleset requires this context before `mode --set ledger`.
    """
    return f"Visual Review gate / {run_type}"


@frozen
class _Status:
    context: str
    state: str
    description: str
    target_url: str
    # The run was created before the switch, so its commit can carry a red status under the old context.
    replaces_legacy: bool = False


def publishes_by_commit(repo: Repo) -> bool:
    return repo.commit_status_gate_enabled


def _newest_run(repo: Repo, commit_sha: str, run_type: str) -> Run | None:
    # GitHub compares status contexts without case, so run types that differ only in case post to one context.
    return (
        Run.objects.using(WRITER_DB)
        .filter(repo_id=repo.id, team_id=repo.team_id, commit_sha=commit_sha, run_type__iexact=run_type)
        .order_by("-created_at", "-id")
        .first()
    )


def guards_stale_approvals(repo: Repo) -> bool:
    """Whether a stale approval can fail a pull request run of the repo: in `ledger` mode with the status gate on.

    The mode decides and not the gate a run was created under. After the switch to `ledger`, the approval
    rows are the baseline, also for a run created in `shadow` mode and finalized after the switch.
    """
    return repo.baseline_mode == BaselineMode.LEDGER and publishes_by_commit(repo)


def _guards_stale_approvals(run: Run, ledger_mode: bool) -> bool:
    """Whether a stale approval can fail the run. A queue run fails on drift by itself."""
    return ledger_mode and run.purpose != RunPurpose.OBSERVE and run.pr_number is not None


def stale_approvals(run: Run) -> list[BaselineApproval]:
    """The stale approvals the run's verdict rests on, or none when the rule does not apply to the run.

    A superseded run has none, because only the newest run of a commit decides its status.
    """
    if run.superseded_by_id is not None or not _guards_stale_approvals(run, guards_stale_approvals(run.repo)):
        return []
    return baseline_approvals.stale_approvals(run)


@frozen
class RunFacts:
    """What the commit status of one run depends on, read before `status_verdict` decides.

    A count that the verdict does not reach for the run stays 0, so its query is not made.
    """

    status: RunStatus
    error_message: str
    purpose: RunPurpose
    approved: bool
    is_partial: bool
    # A finished default-branch run gates nothing, so it reports on its own context and never fails.
    tracking: bool
    changes_summary: str
    unresolved: int = 0
    awaiting_finalize: int = 0
    # Set from the pull request's decisions in ledger mode, and 0 otherwise.
    rejected: int = 0
    accepted: int = 0
    # Who rejected what, when exactly one change is rejected.
    rejected_by: str = ""
    rejected_identifier: str = ""
    hidden_by_quarantine: int = 0
    # 0 also when the stale-approval rule does not apply to the run.
    stale_approvals: int = 0
    # Set for a run the baseline file classified, which passes only when the ledger agrees.
    ledger_recheck: ledger_recheck.LedgerRecheck | None = None
    # The ledger resolved the run at its first commit, because the merge base is older. The run
    # then also lists the default branch's changes since the merge base, and only a merge fixes that.
    clamped: bool = False


@frozen
class StatusVerdict:
    """The state and description of a commit status."""

    state: str
    description: str


# GitHub keeps the first 140 characters of a status description. A partial run appends its note.
_DESCRIPTION_LIMIT = 140 - len(" (partial run)")


def _rejected_description(facts: RunFacts) -> str:
    if facts.rejected > 1:
        return f"{facts.rejected} changes rejected"
    prefix = f"Rejected by {facts.rejected_by or 'a reviewer'}: "
    room = _DESCRIPTION_LIMIT - len(prefix)
    identifier = facts.rejected_identifier
    if len(identifier) > room:
        identifier = identifier[: room - 1] + "…"
    return f"{prefix}{identifier}"


def _review_verdict(facts: RunFacts) -> StatusVerdict:
    if facts.purpose == RunPurpose.OBSERVE:
        if facts.changes_summary:
            return StatusVerdict(
                state="failure", description=f"Visual changes nobody approved: {facts.changes_summary}"
            )
        return StatusVerdict(state="success", description=gating.success_text(facts.hidden_by_quarantine))
    if facts.approved:
        return StatusVerdict(state="success", description="Visual changes approved")
    if facts.rejected > 0:
        return StatusVerdict(state="failure", description=_rejected_description(facts))
    if facts.unresolved > 0:
        if facts.clamped:
            return StatusVerdict(state="failure", description=CLAMPED_CHANGES_DESCRIPTION)
        if facts.accepted > 0:
            total = facts.accepted + facts.unresolved
            need = "needs" if facts.unresolved == 1 else "need"
            return StatusVerdict(
                state="failure",
                description=f"{facts.accepted} of {total} changes accepted, {facts.unresolved} {need} review",
            )
        return StatusVerdict(state="failure", description=f"Visual changes detected: {facts.changes_summary}")
    if facts.awaiting_finalize > 0:
        if facts.accepted == 1:
            return StatusVerdict(state="failure", description="1 change accepted. Finalize the run to pass")
        if facts.accepted > 1:
            return StatusVerdict(
                state="failure", description=f"All {facts.accepted} changes accepted. Finalize the run to pass"
            )
        return StatusVerdict(
            state="failure",
            description=f"{facts.awaiting_finalize} approved change(s) not finalized. Finalize the run to pass this check",
        )
    return StatusVerdict(state="success", description=gating.success_text(facts.hidden_by_quarantine))


def _gating_verdict(facts: RunFacts) -> StatusVerdict:
    """The review verdict, failed when a passing pull request run rests on an approval the ledger has moved past.

    A re-run on the same commit resolves at the same merge-base and passes again, so only this
    check keeps such a run red until the branch is updated.
    """
    verdict = _review_verdict(facts)
    if verdict.state != "success" or facts.stale_approvals == 0:
        return verdict
    noun = "snapshot" if facts.stale_approvals == 1 else "snapshots"
    return StatusVerdict(
        state="failure",
        description=f"Baseline changed after approval: {facts.stale_approvals} {noun}. Update the branch and review again",
    )


def _recheck_verdict(facts: RunFacts, verdict: StatusVerdict) -> StatusVerdict:
    """A pass of a run the baseline file classified holds only when the ledger agrees from the stored hashes.

    The developer can act on a real change or a stale approval, so those verdicts stay. A queue
    run fails, so that the queue drops the pull request instead of waiting on a status that does
    not change without a new run.
    """
    recheck = facts.ledger_recheck
    if recheck is None or verdict.state != "success" or not recheck.needs_new_run:
        return verdict
    if facts.purpose == RunPurpose.OBSERVE:
        return StatusVerdict(state="failure", description="Tested before the switch to ledger mode. Enqueue again")
    if recheck.clamped:
        return StatusVerdict(state="pending", description="Merge master, then re-run Visual Review")
    if not recheck.has_record:
        return StatusVerdict(state="pending", description="Re-run Visual Review: this run has no ledger baseline")
    noun = "snapshot needs" if recheck.unsure == 1 else "snapshots need"
    return StatusVerdict(state="pending", description=f"Re-run Visual Review: {recheck.unsure} {noun} the new baseline")


def _verdict_without_partial_note(facts: RunFacts) -> StatusVerdict:
    if facts.status in (RunStatus.PENDING, RunStatus.PROCESSING):
        return StatusVerdict(state="pending", description="Visual review in progress")
    if facts.status == RunStatus.FAILED or facts.error_message:
        return StatusVerdict(state="error", description=f"Visual review failed: {facts.error_message[:100]}")
    if facts.tracking:
        summary = facts.changes_summary
        description = f"Tracking only: {summary} recorded" if summary else "Tracking only: no visual changes"
        return StatusVerdict(state="success", description=description)
    return _recheck_verdict(facts, _gating_verdict(facts))


def status_verdict(facts: RunFacts) -> StatusVerdict:
    """The state and description of the commit status for one run."""
    verdict = _verdict_without_partial_note(facts)
    if facts.is_partial and not facts.tracking:
        return StatusVerdict(state=verdict.state, description=f"{verdict.description} (partial run)")
    return verdict


def _run_facts(run: Run, repo: Repo, ledger_mode: bool) -> RunFacts:
    """Read what the verdict of the run needs, in the order the verdict reads it.

    Counts go to the writer, because a publish has to see the write that triggered it. With
    `ledger_mode` the stale-approval rule applies too, also when the recheck command asks how
    the status would read before the switch.
    """
    tracking = run.purpose == RunPurpose.OBSERVE and baselines._run_is_on_default_branch(repo, run.branch)
    summary = gating._changes_summary(run)
    decided_without_counts = (
        run.status in (RunStatus.PENDING, RunStatus.PROCESSING, RunStatus.FAILED) or bool(run.error_message) or tracking
    )
    unresolved = awaiting = hidden = stale = rejected = accepted = 0
    rejected_by = rejected_identifier = ""
    recheck: ledger_recheck.LedgerRecheck | None = None
    if not decided_without_counts:
        if run.purpose == RunPurpose.OBSERVE:
            # Drift fails a queue run before the quarantine count matters.
            hidden = 0 if summary else gating.count_hidden_by_quarantine(run, WRITER_DB)
        elif not run.approved and review_decisions.decides_by_pull_request(run):
            review = review_decisions.review_run(run)
            rejections = review.rejections()
            rejected = len(rejections)
            unresolved = review.needs_review_count
            awaiting = accepted = review.awaiting_finalize_count
            if rejected == 1:
                rejected_identifier = rejections[0].key.identifier
                rejecter = rejections[0].by_id
                if rejecter is not None:
                    rejected_by = comment_markdown.approver_labels({rejecter}).get(rejecter, "")
            if not (unresolved or awaiting or rejected):
                hidden = gating.count_hidden_by_quarantine(run, WRITER_DB)
        elif not run.approved:
            unresolved = gating.count_unresolved(run, WRITER_DB)
            awaiting = 0 if unresolved else gating.count_awaiting_finalize(run, WRITER_DB)
            hidden = 0 if unresolved or awaiting else gating.count_hidden_by_quarantine(run, WRITER_DB)
        # A run that already fails on its review needs no stale count and no recheck.
        passes_review = (
            unresolved == 0 and awaiting == 0 and rejected == 0 and not (run.purpose == RunPurpose.OBSERVE and summary)
        )
        if _guards_stale_approvals(run, ledger_mode) and passes_review:
            stale = len(baseline_approvals.stale_approvals(run))
        if passes_review and stale == 0:
            recheck = ledger_recheck.recheck_run(run)
    record = baseline_record.record_for_run(run)
    clamped = record is not None and record.mode == BaselineMode.LEDGER and record.clamped_to_seed
    return RunFacts(
        status=RunStatus(run.status),
        error_message=run.error_message,
        purpose=RunPurpose(run.purpose),
        approved=run.approved,
        is_partial=run.is_partial,
        tracking=tracking,
        changes_summary=summary,
        unresolved=unresolved,
        awaiting_finalize=awaiting,
        rejected=rejected,
        accepted=accepted,
        rejected_by=rejected_by,
        rejected_identifier=rejected_identifier,
        hidden_by_quarantine=hidden,
        stale_approvals=stale,
        ledger_recheck=recheck,
        clamped=clamped,
    )


def _status_of(run: Run, repo: Repo, ledger_mode: bool) -> _Status:
    facts = _run_facts(run, repo, ledger_mode)
    context = gate_context(run.run_type)
    if facts.tracking:
        context = f"{context} (tracking)"
    verdict = status_verdict(facts)
    record = baseline_record.record_for_run(run)
    return _Status(
        context=context,
        state=verdict.state,
        description=verdict.description,
        target_url=app_urls.run_url(run, repo),
        replaces_legacy=not facts.tracking and (record is None or record.mode != BaselineMode.LEDGER),
    )


def _current_status(repo: Repo, commit_sha: str, run_type: str, ledger_mode: bool) -> _Status | None:
    run = _newest_run(repo, commit_sha, run_type)
    if run is None:
        return None
    return _status_of(run, repo, ledger_mode)


def _send(repo: Repo, commit_sha: str, status: _Status) -> ci_status.StatusPost:
    return ci_status._send_commit_status(
        repo,
        commit_sha,
        context=status.context,
        state=status.state,
        description=status.description,
        target_url=status.target_url,
    )


def _post_legacy_replacement(repo: Repo, commit_sha: str, run_type: str) -> ci_status.StatusPost:
    """Turn the context of the publisher for a repo with the gate off green.

    Nothing posts that context once the gate is on, so a pull request that was red before the switch
    would keep that red next to its new verdict. Only a passing gate verdict may replace it, so a
    ruleset that still requires the old context is never satisfied by the replacement alone.
    """
    return ci_status._send_commit_status(
        repo,
        commit_sha,
        context=ci_status.gating_context(run_type),
        state="success",
        description=f"Replaced by {gate_context(run_type)}",
        target_url=None,
    )


def publish_rounds(repo: Repo, commit_sha: str, run_type: str) -> bool:
    """Post the verdict of the newest run until a read after the post finds it unchanged.

    Returns False when the status may not be settled: GitHub refused a post, a read raised, or
    the verdict still changed after the last round. The caller then retries later.
    """
    ledger_mode = repo.baseline_mode == BaselineMode.LEDGER
    try:
        status = _current_status(repo, commit_sha, run_type, ledger_mode)
        for _round in range(MAX_ROUNDS):
            if status is None:
                return True
            posted = _send(repo, commit_sha, status)
            if posted == ci_status.StatusPost.REFUSED:
                return False
            if posted == ci_status.StatusPost.SKIPPED:
                return True
            replaces_legacy = status.replaces_legacy and status.state == "success"
            if replaces_legacy and _post_legacy_replacement(repo, commit_sha, run_type) == ci_status.StatusPost.REFUSED:
                return False
            newer = _current_status(repo, commit_sha, run_type, ledger_mode)
            if newer == status:
                return True
            status = newer
    except Exception:
        logger.warning(
            "visual_review.commit_status_publish_failed", repo_id=str(repo.id), commit_sha=commit_sha, exc_info=True
        )
        return False
    logger.info("visual_review.commit_status_kept_changing", repo_id=str(repo.id), commit_sha=commit_sha)
    return False


def schedule_publish(repo: Repo, commit_sha: str, run_type: str) -> None:
    """Publish through the task once the caller's transaction commits, so a refused post is retried."""
    from ..tasks.tasks import (
        publish_visual_review_commit_status,  # noqa: PLC0415 — avoids the logic/tasks circular import
    )

    team_id, repo_id = repo.team_id, str(repo.id)
    try:
        # After the commit, so the task never reads the state from before the write that triggered it.
        transaction.on_commit(
            lambda: publish_visual_review_commit_status.delay(team_id, repo_id, commit_sha, run_type),
            using=WRITER_DB,
            robust=True,
        )
    except Exception:
        logger.warning(
            "visual_review.commit_status_publish_enqueue_failed",
            repo_id=str(repo.id),
            commit_sha=commit_sha,
            exc_info=True,
        )


def publish_for_pull_requests(repo: Repo, pull_requests: set[tuple[int, str]]) -> None:
    """Publish again, through the task, for the newest run of each (pull request number, run type).

    Runs of any gate are looked up, because a run created in `shadow` mode can rest on approvals that
    the ledger moved past after the switch to `ledger`. Superseded runs are skipped. A merge-queue run
    can carry the pull request's number too, and a stale approval never changes its verdict.
    """
    if not pull_requests:
        return
    newest_runs = (
        Run.objects.using(WRITER_DB)
        .filter(
            repo_id=repo.id,
            pr_number__in={pr_number for pr_number, _run_type in pull_requests},
            run_type__in={run_type for _pr_number, run_type in pull_requests},
            superseded_by__isnull=True,
        )
        .exclude(purpose=RunPurpose.OBSERVE)
        .order_by("pr_number", "run_type", "-created_at", "-id")
        .distinct("pr_number", "run_type")
        .values_list("pr_number", "run_type", "commit_sha")
    )
    commits = {
        (commit_sha, run_type)
        for pr_number, run_type, commit_sha in newest_runs
        if (pr_number, run_type) in pull_requests
    }
    for commit_sha, run_type in sorted(commits):
        schedule_publish(repo, commit_sha, run_type)


def pull_requests_applying(repo: Repo, approvals: list[BaselineApproval]) -> set[tuple[int, str]]:
    """The (pull request number, run type) of each current run whose frozen record applied one of the approvals.

    A stack child applies its parent's approval through the overlay without owning it, so only its
    record links the two.
    """
    if not approvals:
        return set()
    runs = (
        Run.objects.using(WRITER_DB)
        .filter(
            repo_id=repo.id,
            run_type__in={approval.run_type for approval in approvals},
            status=RunStatus.COMPLETED,
            superseded_by__isnull=True,
            pr_number__isnull=False,
            metadata__baseline__candidate_approval_ids__has_any_keys=[str(approval.id) for approval in approvals],
        )
        .values_list("pr_number", "run_type")
        .distinct()
    )
    return {(pr_number, run_type) for pr_number, run_type in runs if pr_number is not None}


def _publish_after_close(repo: Repo, closed: list[BaselineApproval], finished_pull_requests: frozenset[int]) -> None:
    made_over = baseline_approvals.open_approvals_made_over(closed)
    # A run that applied an earlier approval of the same picture stayed fresh through the one that closed.
    predecessors = baseline_approvals.same_picture_predecessors(closed) if closed else []
    pull_requests = pull_requests_applying(repo, [*closed, *predecessors, *made_over])
    pull_requests |= {(approval.pr_number, approval.run_type) for approval in made_over}
    publish_for_pull_requests(
        repo,
        {(pr_number, run_type) for pr_number, run_type in pull_requests if pr_number not in finished_pull_requests},
    )


def publish_after_approvals_close(
    repo: Repo, closed: list[BaselineApproval], finished_pull_requests: frozenset[int] = frozenset()
) -> None:
    """Publish again, once the caller's transaction commits, for the current runs that rest on a closed approval.

    A stack layer's approval can count through the open approval of the layer below it, so its passing
    status rests on that approval staying open. An open approval made over a closed approval's picture
    rests on it too, also when its pull request's current run did not apply the closed approval. Closing
    an approval without a ledger entry changes no ledger hash, so nothing else publishes those runs
    again. The reads and posts run after the commit, so none of them runs under the ledger lock.

    `finished_pull_requests` merged or closed with this change. Their heads gate nothing any more,
    so they keep the status they have.
    """
    if not closed or not guards_stale_approvals(repo):
        return
    transaction.on_commit(
        lambda: _publish_after_close(repo, closed, finished_pull_requests), using=WRITER_DB, robust=True
    )


def publish(repo: Repo, commit_sha: str, run_type: str) -> None:
    """Publish the commit status of a commit and run type. Every status that comes from a run goes through here.

    A post that does not settle is retried by a task, which carries no verdict and publishes what
    holds when it runs.
    """
    if not publish_rounds(repo, commit_sha, run_type):
        schedule_publish(repo, commit_sha, run_type)


def post_blocking_status(run: Run, description: str) -> bool:
    """Post a failing status under the run's gate context right away. True when GitHub accepted it.

    The status holds the pull request out of a merge until the caller publishes the run's verdict again.
    """
    status = _Status(
        context=gate_context(run.run_type),
        state="failure",
        description=description,
        target_url=app_urls.run_url(run, run.repo),
    )
    return _send(run.repo, run.commit_sha, status) == ci_status.StatusPost.POSTED


def publish_for_run(run: Run) -> None:
    """Publish the status of a run's commit once the caller's transaction commits. Does nothing with the gate off.

    Inside the transaction a publish would hold its row locks during the GitHub requests, and could
    read state that a publisher in another transaction overtakes.
    """
    repo = run.repo
    if not publishes_by_commit(repo):
        return
    commit_sha, run_type = run.commit_sha, run.run_type
    transaction.on_commit(lambda: publish(repo, commit_sha, run_type), using=WRITER_DB)


def no_run_needed_detail(outcome: NoRunNeededOutcome, run_type: str) -> str:
    context = gate_context(run_type)
    if outcome == NoRunNeededOutcome.POSTED:
        return f'Posted "{NO_RUN_NEEDED_DESCRIPTION}" to {context}.'
    if outcome == NoRunNeededOutcome.RUN_EXISTS:
        return f"A {run_type} run exists for this commit and sets {context}. Nothing posted."
    return "This repo does not use the commit status as its gate, so the CI job is the check. Nothing posted."


def report_no_run_needed(repo: Repo, report: NoRunNeededInput) -> NoRunNeededOutcome:
    """Post a passing status for a commit that CI decided needs no visual run. Stores nothing.

    Raises `CommitStatusNotPostedError` when GitHub does not take the post, so the CI job that
    reported fails and its re-run repairs the miss.
    """
    if not publishes_by_commit(repo):
        return NoRunNeededOutcome.STATUS_GATE_OFF
    if _newest_run(repo, report.commit_sha, report.run_type) is not None:
        return NoRunNeededOutcome.RUN_EXISTS

    context = gate_context(report.run_type)
    posted = ci_status._send_commit_status(
        repo,
        report.commit_sha,
        context=context,
        state="success",
        description=NO_RUN_NEEDED_DESCRIPTION,
        target_url=None,
    )
    if posted != ci_status.StatusPost.POSTED:
        raise errors.CommitStatusNotPostedError(
            f"GitHub did not accept the status {context} for commit {report.commit_sha[:12]}. "
            "Re-run this job to report it again."
        )
    logger.info(
        "visual_review.no_run_needed_reported",
        repo_id=str(repo.id),
        commit_sha=report.commit_sha,
        run_type=report.run_type,
        branch=report.branch,
        pr_number=report.pr_number,
    )
    # A run created while the report posted owns the status, and the report must not keep it green.
    if _newest_run(repo, report.commit_sha, report.run_type) is not None:
        publish(repo, report.commit_sha, report.run_type)
    return NoRunNeededOutcome.POSTED


def _setup_check_skipped_at(repo: Repo, commit_sha: str, setup_check: str) -> datetime | None:
    """When CI first skipped the job that creates the run on this commit, or None when it did not skip it.

    Lets `GITHUB_READ_REFUSED` through: a refused read is no evidence either way.
    """
    check_runs = github_api.actions_check_runs(repo, commit_sha, setup_check, Priority.BATCH)
    if not check_runs:
        return None
    completed = [check_run.completed_at for check_run in check_runs if check_run.conclusion == "skipped"]
    if len(completed) != len(check_runs) or None in completed:
        return None
    return min(moment for moment in completed if moment is not None)


def _no_run_reported(repo: Repo, commit_sha: str, report_check: str) -> bool:
    """Whether CI's job that reports that the commit needs no run succeeded. Lets `GITHUB_READ_REFUSED` through."""
    check_runs = github_api.actions_check_runs(repo, commit_sha, report_check, Priority.BATCH)
    if not check_runs:
        return False
    return all(check_run.conclusion == "success" for check_run in check_runs)


def _retargeted_since(repo: Repo, pr_numbers: tuple[int, ...], since: datetime) -> bool:
    """Whether a pull request with this head changed its base at or after `since`.

    CI decided the skip against the base the pull request had then. A timeline GitHub does not
    return counts as a change. Lets `GITHUB_READ_REFUSED` through.
    """
    for pr_number in pr_numbers:
        changes = github_api.pull_request_base_changes(repo, pr_number, Priority.BATCH)
        if changes is None or any(changed_at >= since for changed_at in changes):
            return True
    return False


def _verdict_without_run(
    repo: Repo, commit_sha: str, setup_check: str, report_check: str, pr_numbers: tuple[int, ...]
) -> StatusVerdict:
    """The status of a commit that has no run. It passes only when CI skipped the job that creates the run,
    and the job that reports that the commit needs no run succeeded.

    Retention deletes runs, also failed ones, so a missing run proves nothing, and neither does the
    commit's age. A skip decided before the pull request was retargeted gets no status, as a stacked
    head without a run. Lets `GITHUB_READ_REFUSED` through.
    """
    if not setup_check:
        return StatusVerdict(state="pending", description=NO_SETUP_CHECK_DESCRIPTION)
    if not report_check:
        return StatusVerdict(state="pending", description=NO_REPORT_CHECK_DESCRIPTION)
    skipped_at = _setup_check_skipped_at(repo, commit_sha, setup_check)
    if skipped_at is None:
        return StatusVerdict(state="pending", description=RUN_GONE_DESCRIPTION)
    # CI also skips the setup job when the build fails or the workflow is cancelled, so a skip alone
    # does not show that CI decided the commit needs no run.
    if not _no_run_reported(repo, commit_sha, report_check):
        return StatusVerdict(state="pending", description=NO_RUN_NOT_REPORTED_DESCRIPTION)
    if _retargeted_since(repo, pr_numbers, skipped_at):
        return StatusVerdict(state=NO_STATUS_STATE, description="retargeted, no run")
    return StatusVerdict(state="success", description=NO_RUN_NEEDED_FOR_COMMIT_DESCRIPTION)


def _recheck_status(
    repo: Repo, commit_sha: str, run_type: str, setup_check: str, report_check: str, pr_numbers: tuple[int, ...]
) -> _Status:
    """The status of a commit under `ledger` rules, in any mode. Lets `GITHUB_READ_REFUSED` through."""
    run = _newest_run(repo, commit_sha, run_type)
    if run is None:
        verdict = _verdict_without_run(repo, commit_sha, setup_check, report_check, pr_numbers)
        return _Status(
            context=gate_context(run_type), state=verdict.state, description=verdict.description, target_url=""
        )
    return _status_of(run, repo, ledger_mode=True)


def _stacked_without_run(repo: Repo, commit_sha: str, run_type: str, stacked: bool) -> bool:
    """Whether the commit is the head of a pull request on another branch than the default one, and has no run.

    Such a head gets no status. CI decided whether to skip the setup job against the other branch,
    and no workflow runs when the pull request is retargeted, so a pass would outlive the retarget.
    The push after the retarget creates a run.
    """
    return stacked and _newest_run(repo, commit_sha, run_type) is None


def ledger_verdict(
    repo: Repo,
    commit_sha: str,
    run_type: str,
    setup_check: str = "",
    report_check: str = "",
    *,
    stacked: bool = False,
    pr_numbers: tuple[int, ...] = (),
) -> StatusVerdict:
    """The status a commit gets under `ledger` rules, in any mode. Posts nothing.

    The recheck command shows it before the switch, to count what the switch turns red or pending.
    `setup_check` names the CI job that creates the run of this run type, and `report_check` the one that
    reports the commit needs no run. Both belong to the run type: another run type's jobs prove nothing. Lets `GITHUB_READ_REFUSED`
    through, so the caller can tell a refused read from a verdict.
    """
    if _stacked_without_run(repo, commit_sha, run_type, stacked):
        return StatusVerdict(state=NO_STATUS_STATE, description="stacked, no run")
    status = _recheck_status(repo, commit_sha, run_type, setup_check, report_check, pr_numbers)
    return StatusVerdict(state=status.state, description=status.description)


class RecheckPost(StrEnum):
    POSTED = "posted"
    UNCHANGED = "unchanged"
    NOT_SUCCESS = "not_success"
    STACKED_WITHOUT_RUN = "stacked_without_run"
    RETARGETED_WITHOUT_RUN = "retargeted_without_run"
    # GitHub refused a read or a post, or the verdict kept changing. The caller stops.
    STOPPED = "stopped"


@frozen
class RecheckResult:
    outcome: RecheckPost
    # The state of the gate verdict the commit carries now, empty when none was decided.
    state: str = ""


def _app_bot_login() -> str:
    """The login GitHub gives the statuses this app posts, or empty when the instance does not name its app."""
    slug = settings.GITHUB_APP_SLUG
    return f"{slug}[bot]" if slug else ""


def _carries(current: dict[str, github_api.PostedStatus], status: _Status) -> bool:
    """Whether the commit already carries the status, posted by this app.

    Any account with write access can post a status under the same context, and such a status does not count.
    """
    bot_login = _app_bot_login()
    # GitHub keeps the first 140 characters of a description.
    expected = github_api.PostedStatus(state=status.state, description=status.description[:140], creator=bot_login)
    return bool(bot_login) and current.get(status.context) == expected


def publish_recheck(
    repo: Repo,
    commit_sha: str,
    run_type: str,
    setup_check: str,
    report_check: str,
    *,
    current: dict[str, github_api.PostedStatus],
    only_success: bool,
    wait: Callable[[], None],
    stacked: bool = False,
    pr_numbers: tuple[int, ...] = (),
) -> RecheckResult:
    """Post the `ledger_verdict` of a commit unless `current`, what the commit carries now, already has it.

    `wait` runs before every post, so the caller paces writes. With `only_success` a verdict other
    than success is left out. After a post the verdict is read again, so a run created during the
    post owns the status, as in `publish_rounds`.
    """
    if _stacked_without_run(repo, commit_sha, run_type, stacked):
        return RecheckResult(outcome=RecheckPost.STACKED_WITHOUT_RUN)
    try:
        status = _recheck_status(repo, commit_sha, run_type, setup_check, report_check, pr_numbers)
        if status.state == NO_STATUS_STATE:
            return RecheckResult(outcome=RecheckPost.RETARGETED_WITHOUT_RUN)
        if _carries(current, status):
            return RecheckResult(outcome=RecheckPost.UNCHANGED, state=status.state)
        if only_success and status.state != "success":
            return RecheckResult(outcome=RecheckPost.NOT_SUCCESS)
        for _round in range(MAX_ROUNDS):
            wait()
            if _send(repo, commit_sha, status) != ci_status.StatusPost.POSTED:
                return RecheckResult(outcome=RecheckPost.STOPPED)
            newer = _recheck_status(repo, commit_sha, run_type, setup_check, report_check, pr_numbers)
            # A newer verdict that is not success waits for the run without `only_success`.
            if newer == status or newer.state == NO_STATUS_STATE or (only_success and newer.state != "success"):
                return RecheckResult(outcome=RecheckPost.POSTED, state=status.state)
            status = newer
    except github_api.GITHUB_READ_REFUSED:
        return RecheckResult(outcome=RecheckPost.STOPPED)
    return RecheckResult(outcome=RecheckPost.STOPPED)


def replace_legacy_status(
    repo: Repo,
    commit_sha: str,
    run_type: str,
    *,
    gate_state: str,
    current: dict[str, github_api.PostedStatus],
    wait: Callable[[], None],
) -> RecheckPost:
    """Turn the context of the publisher for a repo with the gate off green when it is not.

    The gate context replaces it, and nothing posts the old one once the gate is on, so a pull
    request that was red before the switch would keep that red next to its new verdict.
    """
    # Only a passing gate verdict replaces it, so a ruleset that still requires the old context is
    # never satisfied by the replacement alone.
    if gate_state != "success":
        return RecheckPost.UNCHANGED
    legacy = current.get(ci_status.gating_context(run_type))
    if legacy is None or legacy.state == "success":
        return RecheckPost.UNCHANGED
    wait()
    posted = _post_legacy_replacement(repo, commit_sha, run_type)
    return RecheckPost.POSTED if posted == ci_status.StatusPost.POSTED else RecheckPost.STOPPED
