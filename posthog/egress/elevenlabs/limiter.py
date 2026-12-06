"""ElevenLabs egress budget.

ElevenLabs meters per workspace and bills text to speech per character, and a PostHog instance holds
a single ElevenLabs API key, so the whole instance draws from one shared budget under a constant
scope. ElevenLabs limits concurrency by plan and publishes no request rate, so the defaults below are
operator ceilings on spend, not observed provider limits. Raise them in settings when real traffic
outgrows them.

Importing this module registers the policy as a side effect, so import it (directly or via
``consume_elevenlabs_sync``) before using an ``elevenlabs:...`` limiter key.
"""

from posthog.egress.limiter.outbound import get_outbound_rate_limiter
from posthog.egress.limiter.policies import Priority, per_minute_and_hourly_policy, register_policy

ELEVENLABS_DOMAIN = "elevenlabs"

# One ElevenLabs workspace per instance, so a constant id carries the instance-wide shared budget.
ACCOUNT_SCOPE_ID = "default"

register_policy(
    ELEVENLABS_DOMAIN,
    per_minute_and_hourly_policy(
        per_minute_setting="ELEVENLABS_EGRESS_PER_MINUTE_BUDGET",
        per_minute_default=120,
        hourly_setting="ELEVENLABS_EGRESS_HOURLY_BUDGET",
        hourly_default=1_500,
    ),
)


def elevenlabs_account_key() -> str:
    """Limiter key for the instance's single ElevenLabs workspace, which is the unit ElevenLabs meters."""
    return f"{ELEVENLABS_DOMAIN}:account:{ACCOUNT_SCOPE_ID}"


def consume_elevenlabs_sync(n: int = 1, *, priority: Priority = Priority.BATCH, source: str = "unknown") -> bool:
    """Reserve ``n`` requests against the instance's ElevenLabs budget. Returns False when the budget
    (or this ``priority``'s reserved floor) is exhausted, so degrade gracefully rather than calling out."""
    return get_outbound_rate_limiter().consume_sync(elevenlabs_account_key(), n, priority=priority, source=source)
