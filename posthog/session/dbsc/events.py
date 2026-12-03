import structlog
from prometheus_client import Counter

logger = structlog.get_logger(__name__)

REGISTRATIONS_COUNTER = Counter(
    "posthog_dbsc_registrations_total",
    "DBSC registration attempts, by outcome",
    labelnames=["outcome"],
)
REFRESHES_COUNTER = Counter(
    "posthog_dbsc_refreshes_total",
    "DBSC bound-cookie refresh attempts, by outcome",
    labelnames=["outcome"],
)


def record_registration(outcome: str, *, user_id: int | None) -> None:
    REGISTRATIONS_COUNTER.labels(outcome=outcome).inc()
    if outcome == "bound":
        logger.info("dbsc_registered", user_id=user_id)
    else:
        logger.info("dbsc_registration_failed", outcome=outcome, user_id=user_id)


def record_refresh(outcome: str, *, user_id: int | None) -> None:
    REFRESHES_COUNTER.labels(outcome=outcome).inc()
    if outcome not in ("refreshed", "challenged"):
        logger.info("dbsc_refresh_failed", outcome=outcome, user_id=user_id)
