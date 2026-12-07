"""The highlight categories, their anchors and weights, and the anchor version a rank is stamped with."""

from typing import Literal

from posthog.dataclasses import frozen

HighlightCategory = Literal["failure", "struggle", "revenue", "routine"]

# Bump when an anchor changes: scores from different anchor sets do not compare, so the feed
# ignores ranks written under another version until they age out of the window.
ANCHOR_VERSION = 1

ANCHORS: dict[HighlightCategory, dict[str, str]] = {
    "failure": {
        "error_message": "The user saw an error message and the action they tried failed.",
        "request_failed": "A request failed or the page crashed, showing an error to the user.",
        "silent_click": "The user clicked a button and nothing happened; the action silently did not work.",
        "endless_spinner": "The page got stuck loading and the user waited on a spinner that never finished.",
        "dead_end": "The user was blocked by a dead end, a 404 page, or an access denied message.",
    },
    "struggle": {
        "repeated_action": "The user repeated the same action several times because it did not give the result they expected.",
        "rage_click": "The user rage clicked and gave up on the task without finishing.",
        "form_abandoned": "The user hit a validation error or confusing state in a form and abandoned it.",
        "stuck_trying": "The user was stuck: they tried several different ways to do one thing and none worked.",
        "workaround": "The user worked around a broken or missing feature to get their task done.",
    },
    "revenue": {
        "cancel_or_downgrade": "The user went to billing to cancel their subscription or downgrade their plan.",
        "payment_failed": "The user tried to upgrade or pay but the upgrade or payment failed.",
        "usage_limit": "The user hit a usage limit that stopped a feature from working.",
        "frustrated_support": "The user contacted support frustrated about a problem.",
    },
    "routine": {
        "completed_task": "The user browsed normally and completed what they came to do without any issues.",
        "nothing_notable": "A routine session with nothing notable: normal navigation and expected behavior.",
        "few_pages": "The user viewed a few pages and left; nothing went wrong.",
        "nothing_stands_out": "Nothing stands out in this session.",
        "no_friction": "Routine session with no errors or friction; the user did what they intended.",
        "pricing_docs": "The user browsed the pricing page and documentation normally.",
        "task_success": "The user successfully completed the task without problems.",
        "exploring_site": "The user explored different sections of the website to learn about the product.",
        "reading_docs": "The user read through a product or documentation page.",
        "reviewing_list": "The user looked through a list and opened a few items to review them.",
        "left_early": "The user started something and left before finishing, with no sign of a problem.",
        "never_reached": "The user never reached the part of the product this check is about.",
    },
}

ISSUE_CATEGORIES: tuple[HighlightCategory, ...] = ("failure", "struggle", "revenue")

# Struggle picks rated worth watching less often than failure and revenue picks in a blind rating.
CATEGORY_WEIGHT: dict[str, float] = {"failure": 1.0, "revenue": 1.0, "struggle": 0.85}


@frozen
class HighlightRank:
    category: HighlightCategory
    contrast: float
