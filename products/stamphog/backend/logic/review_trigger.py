"""Why stamphog looked at a PR, derived from its provenance and the repo's review mode.

One rule, two Python callers: the API derives it for a stored run, and the invocation builder sends
it to the reviewer. A third expression of the same precedence lives in SQL
(``facade/api.py::_filter_by_trigger``) and cannot share this code, so that one stays hand-synced.
"""

from __future__ import annotations

from typing import Any

from ..facade.enums import ReviewMode, ReviewTrigger

# A follow-up run records here whether it is silent and which run it follows.
FOLLOW_UP_OUTPUT_KEY = "follow_up"


def is_silent_output(output: dict[str, Any] | None) -> bool:
    """Whether a run with this output posts only an approval and keeps every other verdict off the PR.

    Read from what the run carries from its creation: the stamped silent trigger, or a follow-up
    marked silent.
    """
    output = output or {}
    clean_review = output.get("review_trigger") == ReviewTrigger.REVIEWHOG_CLEAN
    return clean_review or (output.get(FOLLOW_UP_OUTPUT_KEY) or {}).get("silent") is True


def derive_review_trigger(
    *,
    has_inbox_review: bool,
    review_mode: ReviewMode | str,
    has_manual_review: bool = False,
    has_bot_admission: bool = False,
) -> ReviewTrigger:
    """Inbox provenance outranks a bot admission, both outrank a manual request, and all outrank the repo mode.

    A self-driving run is dispatched from the inbox whether or not the repo also reviews every PR
    event, so a repo in ALL mode still reports SELF_DRIVING for those PRs. A bot admission exists
    only because the policy named the author, so it reports BOT_ADMISSION in either mode. A manual
    request is an explicit ask, so it reports MANUAL in either mode.
    """
    if has_inbox_review:
        return ReviewTrigger.SELF_DRIVING
    if has_bot_admission:
        return ReviewTrigger.BOT_ADMISSION
    if has_manual_review:
        return ReviewTrigger.MANUAL
    if review_mode == ReviewMode.LABEL:
        return ReviewTrigger.LABEL
    return ReviewTrigger.ALL


def trigger_for_run(*, output: dict[str, Any] | None, review_mode: ReviewMode | str) -> str:
    """The trigger to tell the reviewer, preferring what was stamped when the run was created.

    The reviewer reads this as fact in its trusted block, so it has to describe the delivery that
    admitted the run. Deriving it live would read a ``review_mode`` an admin may have changed since,
    and an ALL to LABEL switch would assert a request label the PR does not carry.

    Runs created before the stamp existed have nothing to read, so they derive it live as before.
    The facade does not call this: its display value is paired with a SQL filter, so it reads only
    the stamps that filter can match (``facade/api.py::_derive_trigger``).
    """
    stamped = (output or {}).get("review_trigger")
    if stamped:
        return str(stamped)
    return derive_review_trigger(
        has_inbox_review=bool((output or {}).get("inbox_review")),
        has_manual_review=bool((output or {}).get("manual_review")),
        has_bot_admission=bool((output or {}).get("bot_admission")),
        review_mode=review_mode,
    ).value
