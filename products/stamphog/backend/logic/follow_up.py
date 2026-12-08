"""Decide whether a push continues an earlier request for a review.

The rules are in products/stamphog/AGENTS.md under "Follow-ups (a request lasts across pushes)".
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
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
# Enough runs to count the cap past failed runs in between.
FOLLOW_UP_HISTORY_RUNS = 20

_PATH_DENY_GATES = frozenset({"deny-list", "tier"})


@frozen
class FollowUp:
    """A follow-up review of a pushed head. ``origin`` is the trigger that started its chain."""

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


def follow_up_after(latest: ReviewRun, *, head_sha: str, base_moved: bool = False) -> FollowUp | None:
    """The follow-up that a new ``head_sha`` gets, when the PR's latest run answered a request.

    ``base_moved`` says a base retarget changed the diff, so a run of the same head no longer covers it.
    The caller still applies the quiet cap and the checks that need GitHub.
    """
    output = latest.output or {}
    trigger = output.get("review_trigger")
    if trigger not in REQUEST_TRIGGERS:
        return None
    # Nobody asked for a clean PostHog Review's run, so only its approval makes a request.
    if trigger == ReviewTrigger.REVIEWHOG_CLEAN and latest.verdict != ReviewVerdict.APPROVED:
        return None
    follow_up = FollowUp(silent=latest.is_silent, after_run_id=str(latest.id), origin=follow_up_origin(output))
    if latest.head_sha == head_sha and not base_moved:
        # A follow-up whose workflow start failed is still QUEUED here, and its retry must reach the restart.
        if latest.status != ReviewRunStatus.QUEUED or FOLLOW_UP_OUTPUT_KEY not in output:
            return None
        return dataclasses.replace(follow_up, after_run_id=str(output[FOLLOW_UP_OUTPUT_KEY].get("after_run_id", "")))
    if latest.status == ReviewRunStatus.GATED:
        # A pending attestation check is stored as a GATED WAIT too. Only a gate denial ends the request.
        return follow_up if (latest.gate_result or {}).get("final_verdict") == "WAIT" else None
    if latest.status != ReviewRunStatus.COMPLETED or latest.verdict in (ReviewVerdict.APPROVED, ReviewVerdict.WAIT):
        return follow_up
    if latest.verdict == ReviewVerdict.REFUSED and not only_a_human_can_approve(
        parse_reviewer_output(output.get("reviewer_raw", ""))
    ):
        return dataclasses.replace(follow_up, silent=True)
    return None


def quiet_misses(runs: Iterable[Mapping[str, Any]]) -> int:
    """How many silent follow-ups in a row, newest first, ended without an approval.

    Each row holds a run's ``status``, ``verdict`` and ``follow_up`` output. A failed run counts,
    because it can cost as much as a review. A run in flight neither counts nor ends the row.
    """
    misses = 0
    for run in runs:
        if run["status"] not in (ReviewRunStatus.COMPLETED, ReviewRunStatus.GATED, ReviewRunStatus.FAILED):
            continue
        if (run["follow_up"] or {}).get("silent") is not True or run["verdict"] == ReviewVerdict.APPROVED:
            break
        misses += 1
    return misses


def person_decided(reviews: list[dict[str, Any]], author_login: str) -> bool:
    """Whether a person's standing review approves the PR or requests changes on it."""
    states = standing_human_reviews(reviews, author_login).values()
    return any(state in ("APPROVED", "CHANGES_REQUESTED") for state in states)
