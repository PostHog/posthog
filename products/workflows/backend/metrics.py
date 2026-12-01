"""The metric vocabulary the self-optimising loop reads.

Kept in one place because the two sides of a suggestion have to agree: whatever writes the evidence
- a Scout, over the API - and the outcome endpoint that reports what the change did. If they name
different metrics, a proposal's "before" and "after" stop being comparable.
"""

from datetime import UTC, datetime

HOG_FLOW_VERSION_APP_SOURCE = "hog_flow_version"

TARGET_SEND_METRIC = "email_sent"
TARGET_OPEN_METRIC = "email_opened"
TARGET_CLICK_METRIC = "email_link_clicked"

TARGET_UNTRACKED_METRIC = "email_untracked"

GUARDRAIL_METRICS = ("email_blocked", "email_bounced")
GUARDRAIL_LABELS = {"email_blocked": "complaint rate", "email_bounced": "bounce rate"}

TARGET_CONVERSION_METRIC = "conversion_by_start"
RUN_STARTED_METRIC = "triggered"
CONVERSION_BY_START_RECORDED_SINCE = datetime(2026, 11, 13, tzinfo=UTC)
REQUEST_STARTED_TRIGGERS = frozenset({"webhook", "tracking_pixel", "manual"})
REQUEST_STARTS_VERSIONED_SINCE = datetime(2026, 11, 28, tzinfo=UTC)

TARGET_METRICS: dict[str, tuple[str, str, str]] = {
    TARGET_OPEN_METRIC: (TARGET_OPEN_METRIC, "tracked_sends", "email open rate"),
    TARGET_CLICK_METRIC: (TARGET_CLICK_METRIC, "tracked_sends", "click rate"),
    "email_bounced": ("email_bounced", "sends", "bounce rate"),
    "email_blocked": ("email_blocked", "sends", "complaint rate"),
    TARGET_CONVERSION_METRIC: (TARGET_CONVERSION_METRIC, "runs", "conversion rate"),
}

UNAVAILABLE_GUARDRAILS = ("unsubscribe rate",)

MIN_EVIDENCE_SAMPLE = 20
