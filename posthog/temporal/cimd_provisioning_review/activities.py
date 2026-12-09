from collections.abc import Callable, Mapping

import structlog
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.api.oauth.cimd import registrable_domain
from posthog.api.oauth.provisioning_review import append_run_log, settle_review
from posthog.egress.firecrawl import FirecrawlNotConfigured
from posthog.models.oauth_provisioning_review import (
    CIMDProvisioningReview,
    ProvisioningReviewStage,
    ProvisioningReviewStatus,
)
from posthog.sync import database_sync_to_async_pool
from posthog.temporal.cimd_provisioning_review.research import research_domain
from posthog.temporal.cimd_provisioning_review.types import (
    CIMDProvisioningReviewInputs,
    ReviewOutcome,
    SettleReviewInputs,
    StageResult,
)

logger = structlog.get_logger(__name__)

_ALREADY_SETTLED = StageResult(outcome=ReviewOutcome.ALREADY_SETTLED, stage="", reason="")
RESEARCH_DONE_REASON = "Research collected, waiting for staff"


def _pending_review(application_id: str) -> CIMDProvisioningReview | None:
    return (
        CIMDProvisioningReview.objects.select_related("application")
        .filter(application_id=application_id, status=ProvisioningReviewStatus.PENDING)
        .first()
    )


def homepage_url(domain: str, metadata_document: Mapping[str, object] | None) -> str:
    """The client's own homepage when its document names one on the client's domain, else the
    domain's root. A homepage on another domain proves nothing about this one."""
    client_uri = (metadata_document or {}).get("client_uri")
    if isinstance(client_uri, str) and client_uri.startswith("https://") and registrable_domain(client_uri) == domain:
        return client_uri
    return f"https://{domain}/"


def _logged_step[T](application_id: str, step: str, run: Callable[[], T]) -> T:
    """Run one step and write a failed attempt to the review's run log before Temporal retries it,
    so staff see why a review is slow without opening Temporal."""
    info = activity.info()
    try:
        return run()
    except Exception as error:
        append_run_log(
            application_id,
            step,
            f"Attempt {info.attempt} failed: {error.__class__.__name__}: {error}"[:500],
            level="error",
            attempt=info.attempt,
            workflow_run_id=info.workflow_run_id,
        )
        raise


def _research(application_id: str) -> StageResult:
    """Collect the web evidence staff read on the review. Nothing automated decides a review: every
    one goes to staff, because the evidence includes text the partner wrote."""
    review = _pending_review(application_id)
    if review is None:
        return _ALREADY_SETTLED

    # A retry reuses the evidence, so it does not pay for the searches again.
    if review.research_evidence is None:
        try:
            found = research_domain(
                review.domain,
                homepage_url=homepage_url(review.domain, review.metadata_document),
                client_name=review.application.name,
            )
        except FirecrawlNotConfigured as error:
            raise ApplicationError(str(error), non_retryable=True) from error
        review.research_evidence = found.to_json()
        review.save(update_fields=["research_evidence"])
        append_run_log(
            application_id,
            "research",
            (
                f"Homepage {found.homepage.url} {'reachable' if found.homepage.reachable else 'unreachable'}, "
                f"{len(found.about_the_client.results)} results about the client, "
                f"{len(found.about_the_domain.results)} results about the domain, "
                f"{len(found.abuse_reports.results)} results for abuse reports"
            ),
        )

    logger.info("cimd_provisioning_review_researched", application_id=application_id)
    return StageResult(
        outcome=ReviewOutcome.NEEDS_HUMAN, stage=ProvisioningReviewStage.RESEARCH, reason=RESEARCH_DONE_REASON
    )


def _settle(inputs: SettleReviewInputs) -> bool:
    # A run started by an earlier release can still carry an accept or a reject. Staff decide those too.
    if inputs.outcome == ReviewOutcome.ALREADY_SETTLED:
        raise ApplicationError(f"{inputs.outcome} does not settle a review", non_retryable=True)
    return settle_review(
        inputs.application_id,
        status=ProvisioningReviewStatus.NEEDS_HUMAN,
        stage=ProvisioningReviewStage(inputs.stage),
        reason=inputs.reason,
    )


@activity.defn(name="cimd-provisioning-review-research")
async def research_partner(inputs: CIMDProvisioningReviewInputs) -> StageResult:
    return await database_sync_to_async_pool(_logged_step)(
        inputs.application_id, "research", lambda: _research(inputs.application_id)
    )


@activity.defn(name="cimd-provisioning-review-settle")
async def settle_partner_review(inputs: SettleReviewInputs) -> bool:
    return await database_sync_to_async_pool(_settle)(inputs)
