"""Decide whether a push continues an earlier request for a review.

A request is a review that someone asked for: the trigger label, a manual request, or a silent review
that approved. A pushed head from a fork never continues one, because a person without write access to
the base repository can push to a fork. In label mode a push to a PR without the trigger label starts no review of its own. When
the PR's latest run answered a request, the push gets a follow-up review instead, so the author does not
have to ask again after every push.

A follow-up is visible after a visible approval, a WAIT or a failure, the same as the run before it. After a
refusal it is silent: the PR saw the refusal once, and a follow-up posts only an approval. A follow-up of a
silent run stays silent.

The request ends, and the push starts no review, when:

- a refusal names the changed paths alone, or the run escalated, because only a person can lift those,
- a deterministic gate denied the PR,
- a person approved the PR or requested changes on it,
- `QUIET_FOLLOW_UPS_PER_PR` silent follow-ups in a row did not approve.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from posthog.dataclasses import frozen

from ..facade.enums import ReviewRunStatus, ReviewTrigger, ReviewVerdict
from .broadcast_requests import standing_human_reviews
from .review_trigger import FOLLOW_UP_OUTPUT_KEY
from .reviewer import ReviewerVerdict, parse_reviewer_output

if TYPE_CHECKING:
    from ..models import ReviewRun

# The stamped triggers of a run that answered a request.
REQUEST_TRIGGERS = frozenset(
    {ReviewTrigger.LABEL, ReviewTrigger.MANUAL, ReviewTrigger.REVIEWHOG_CLEAN, ReviewTrigger.FOLLOW_UP}
)

# Bounds what one PR can spend on silent reviews that nobody sees.
QUIET_FOLLOW_UPS_PER_PR = 5
# Enough of the PR's newest runs to count the cap past failed runs in between.
FOLLOW_UP_HISTORY_RUNS = 20

_PATH_DENY_GATES = frozenset({"deny-list", "tier"})


@frozen
class FollowUp:
    """A follow-up review of a pushed head, and the run whose request it continues.

    ``origin`` is the trigger that started the request, carried along the whole chain of follow-ups,
    so a switch that gates that trigger still holds for every later push.
    """

    silent: bool
    after_run_id: str
    origin: str

    def as_output(self) -> dict[str, Any]:
        return {FOLLOW_UP_OUTPUT_KEY: {"silent": self.silent, "after_run_id": self.after_run_id, "origin": self.origin}}


def follow_up_origin(output: dict[str, Any] | None) -> str:
    """The trigger that started the request a run belongs to."""
    output = output or {}
    return str((output.get(FOLLOW_UP_OUTPUT_KEY) or {}).get("origin") or output.get("review_trigger") or "")


def deny_categories(parsed: ReviewerVerdict) -> list:
    return (parsed.gate_result.get("classification") or {}).get("deny_categories") or []


def only_a_human_can_approve(parsed: ReviewerVerdict) -> bool:
    """True when the changed paths alone refused the PR, so a re-review of the same files refuses again.

    A deny on migrations alone is excluded: a rerun of the `Migration risk` check at the same head can lift it.
    A WAIT is excluded too: it waits on a pending check that can lift the deny, and re-reviews once that check reports.
    """
    if parsed.verdict not in (ReviewVerdict.REFUSED, ReviewVerdict.ESCALATE):
        return False
    gates = [g for g in parsed.gate_result.get("gates") or [] if isinstance(g, dict)]
    failed = {g.get("gate") for g in gates if not g.get("passed", True)}
    return bool(failed) and failed <= _PATH_DENY_GATES and deny_categories(parsed) != ["migrations"]


def _quiet_misses(runs: Sequence[ReviewRun]) -> int:
    """How many silent follow-ups in a row, newest first, ended without an approval.

    A failed one counts, because it can cost as much as a review. A superseded run, or one still in
    flight, neither counts nor ends the row.
    """
    misses = 0
    for run in runs:
        if run.status not in (ReviewRunStatus.COMPLETED, ReviewRunStatus.GATED, ReviewRunStatus.FAILED):
            continue
        if FOLLOW_UP_OUTPUT_KEY not in (run.output or {}) or not run.is_silent:
            break
        if run.verdict == ReviewVerdict.APPROVED:
            break
        misses += 1
    return misses


def _request_continues(latest: ReviewRun, *, head_sha: str, base_moved: bool) -> FollowUp | None:
    output = latest.output or {}
    trigger = output.get("review_trigger")
    if trigger not in REQUEST_TRIGGERS:
        return None
    # A clean PostHog Review starts a silent run that nobody asked for. Only its approval makes a request.
    if trigger == ReviewTrigger.REVIEWHOG_CLEAN and latest.verdict != ReviewVerdict.APPROVED:
        return None
    origin = follow_up_origin(output)
    if latest.head_sha == head_sha and not base_moved:
        # A follow-up whose workflow never started is still QUEUED at this head. A retry of its
        # delivery must reach the code that restarts it, so the request still holds.
        stranded = latest.status == ReviewRunStatus.QUEUED and FOLLOW_UP_OUTPUT_KEY in output
        if not stranded:
            return None
        after_run_id = str(output[FOLLOW_UP_OUTPUT_KEY].get("after_run_id", ""))
        return FollowUp(silent=latest.is_silent, after_run_id=after_run_id, origin=origin)
    after_run_id = str(latest.id)
    if latest.status not in (ReviewRunStatus.COMPLETED, ReviewRunStatus.GATED):
        # A run in flight, one a base retarget superseded, or one that failed gave no verdict, so
        # the request carries on as it was.
        return FollowUp(silent=latest.is_silent, after_run_id=after_run_id, origin=origin)
    if latest.status == ReviewRunStatus.GATED:
        # A pending attestation check, such as `Migration risk`, is stored as a GATED WAIT too. Only a
        # gate denial ends the request.
        if (latest.gate_result or {}).get("final_verdict") != "WAIT":
            return None
        return FollowUp(silent=latest.is_silent, after_run_id=after_run_id, origin=origin)
    if latest.verdict in (ReviewVerdict.APPROVED, ReviewVerdict.WAIT):
        return FollowUp(silent=latest.is_silent, after_run_id=after_run_id, origin=origin)
    if latest.verdict != ReviewVerdict.REFUSED:
        return None
    if only_a_human_can_approve(parse_reviewer_output(output.get("reviewer_raw", ""))):
        return None
    return FollowUp(silent=True, after_run_id=after_run_id, origin=origin)


def follow_up_after(runs: Sequence[ReviewRun], *, head_sha: str, base_moved: bool = False) -> FollowUp | None:
    """The follow-up that a new ``head_sha`` gets, or None when no request continues.

    ``runs`` are the PR's runs newest first. The first is the latest run, superseded or not, and
    the rest leave out superseded runs, up to ``FOLLOW_UP_HISTORY_RUNS`` of them. ``base_moved`` says a base retarget
    changed the diff, so a run of the same head no longer covers it.
    """
    if not runs:
        return None
    follow_up = _request_continues(runs[0], head_sha=head_sha, base_moved=base_moved)
    if follow_up is None:
        return None
    if follow_up.silent and _quiet_misses(runs) >= QUIET_FOLLOW_UPS_PER_PR:
        return None
    return follow_up


def person_decided(reviews: list[dict[str, Any]], author_login: str) -> bool:
    """Whether a person's standing review approves the PR or requests changes on it.

    Either way a person took the PR over, so an approval from stamphog adds nothing.
    """
    states = standing_human_reviews(reviews, author_login).values()
    return any(state in ("APPROVED", "CHANGES_REQUESTED") for state in states)
