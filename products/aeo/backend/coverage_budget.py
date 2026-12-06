"""Request budgets for prompt coverage reads, which apply whether or not the general API throttles are on."""

import structlog

from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.token_bucket import BucketDecision, Budget, consume, refund

logger = structlog.get_logger(__name__)

# A filter change in the Prompts tab is one read, so these clear a few people working the list while bounding a
# loop of cold reads. One reader gets half the project's budget, so they can't spend all of it.
PROJECT_BUDGET = Budget(burst=120, per_hour=1200)
READER_BUDGET = Budget(burst=60, per_hour=600)


def admit_coverage_read(team_id: int, user_id: int) -> int | None:
    """Charges one coverage read to the reader's bucket, then to the project's. Returns the seconds to wait when
    either is empty, or None when the read may run. A child environment shares its parent's buckets, as its reads
    resolve to the parent's data. When Redis can't answer, the read runs."""
    project_id = resolve_effective_team_id(team_id)
    reader_key = f"aeo_coverage_rate:reader:{project_id}:{user_id}"
    reader = consume(reader_key, READER_BUDGET)
    if isinstance(reader, BucketDecision) and not reader.allowed:
        return reader.retry_after
    project = consume(f"aeo_coverage_rate:project:{project_id}", PROJECT_BUDGET)
    if isinstance(project, BucketDecision) and not project.allowed:
        if isinstance(reader, BucketDecision):
            refund(reader_key, READER_BUDGET)
        return project.retry_after
    if not isinstance(reader, BucketDecision) or not isinstance(project, BucketDecision):
        logger.warning("aeo_coverage_budget_unavailable", project_id=project_id)
    return None
