import uuid
from datetime import timedelta

import pytest
import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from parameterized import parameterized
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.api.oauth.provisioning_review import send_partner_review_email, settle_review
from posthog.egress.firecrawl import FirecrawlNotConfigured, FirecrawlScrape, FirecrawlScrapeFailed, FirecrawlSearch
from posthog.email import WORKFLOWS_TEMPLATE_ID_MAP
from posthog.models import Organization, OrganizationMembership, User
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.oauth_provisioning import ProvisioningConfig
from posthog.models.oauth_provisioning_review import (
    CIMDProvisioningReview,
    ProvisioningReviewStage,
    ProvisioningReviewStatus,
)
from posthog.tasks.test.utils_email_tests import mock_email_messages
from posthog.temporal.cimd_provisioning_review.activities import RESEARCH_DONE_REASON, _research, _settle, homepage_url
from posthog.temporal.cimd_provisioning_review.research import research_domain
from posthog.temporal.cimd_provisioning_review.types import (
    CIMDProvisioningReviewInputs,
    ReviewOutcome,
    SettleReviewInputs,
    StageResult,
)
from posthog.temporal.cimd_provisioning_review.workflow import CIMDProvisioningReviewWorkflow


class TestHomepageUrl(SimpleTestCase):
    @parameterized.expand(
        [
            ("own_homepage", "https://www.example.com/product", "https://www.example.com/product"),
            # A homepage on another domain would let a fake client borrow a real company's site as evidence.
            ("another_domains_homepage", "https://stripe.com/", "https://example.com/"),
            ("plain_http", "http://example.com/", "https://example.com/"),
            ("no_client_uri", None, "https://example.com/"),
        ]
    )
    def test_research_scrapes_only_the_clients_own_domain(self, _name, client_uri, expected):
        assert homepage_url("example.com", {"client_uri": client_uri}) == expected


def _search(query: str, **_: object) -> FirecrawlSearch:
    return FirecrawlSearch(query=query, results=())


class TestResearchDomain(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "own_page",
                FirecrawlScrape(url="u", final_url="https://www.example.com/", title="Example", status_code=200),
                True,
                "Example",
                None,
            ),
            (
                "page_not_found",
                FirecrawlScrape(url="u", final_url="https://example.com/", status_code=404),
                False,
                None,
                None,
            ),
            # Another company's site says nothing about this client, so its content never reaches staff as evidence.
            (
                "redirect_elsewhere",
                FirecrawlScrape(url="u", final_url="https://stripe.com/", title="Stripe", status_code=200),
                True,
                None,
                "stripe.com",
            ),
            ("site_failed_to_load", FirecrawlScrapeFailed("unsuccessful"), False, None, None),
            # Firecrawl answers 500 when the target site does not resolve.
            ("site_does_not_exist", FirecrawlScrapeFailed("engines failed", status_code=500), False, None, None),
        ]
    )
    def test_homepage_evidence(self, _name, scraped, reachable, title, redirected_to):
        with (
            patch("posthog.temporal.cimd_provisioning_review.research.scrape", side_effect=[scraped]),
            patch("posthog.temporal.cimd_provisioning_review.research.search", side_effect=_search),
        ):
            homepage = research_domain(
                "example.com", homepage_url="https://example.com/", client_name="Example"
            ).homepage

        assert (homepage.reachable, homepage.title, homepage.redirected_to_domain) == (reachable, title, redirected_to)

    def test_a_firecrawl_rate_limit_is_retried_not_reported_as_a_dead_site(self):
        status_code = 429
        with (
            patch(
                "posthog.temporal.cimd_provisioning_review.research.scrape",
                side_effect=FirecrawlScrapeFailed("busy", status_code=status_code),
            ),
            patch("posthog.temporal.cimd_provisioning_review.research.search", side_effect=_search),
            pytest.raises(FirecrawlScrapeFailed),
        ):
            research_domain("example.com", homepage_url="https://example.com/", client_name="Example")


def _make_app(client_id: str = "https://app.example.com/client.json", **provisioning: bool) -> OAuthApplication:
    return OAuthApplication.objects.create(
        name="Example",
        client_id=client_id,
        is_cimd_client=True,
        client_secret="",
        client_type=OAuthApplication.CLIENT_PUBLIC,
        authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
        redirect_uris="https://app.example.com/callback",
        algorithm="RS256",
        is_provisioning_partner=True,
        _provisioning_config=ProvisioningConfig(
            can_create_accounts=True, can_provision_resources=True, **provisioning
        ).model_dump(mode="json"),
    )


class TestSettleReview(APIBaseTest):
    # Runs started by an earlier release can still carry an accept or a reject, and staff decide those too.
    @parameterized.expand(
        [(outcome,) for outcome in (ReviewOutcome.ACCEPT, ReviewOutcome.REJECT, ReviewOutcome.NEEDS_HUMAN)]
    )
    @time_machine.travel("2026-11-16T12:00:00Z", tick=False)
    def test_every_outcome_waits_for_staff_with_provisioning_off(self, outcome):
        app = _make_app()
        CIMDProvisioningReview.objects.create(application=app, domain="example.com")
        OAuthAccessToken.objects.create(
            application=app, user=self.user, token="pha_review_token", expires=timezone.now() + timedelta(hours=1)
        )

        with (
            patch("posthog.api.oauth.provisioning_review.send_partner_review_email") as send_email,
            self.captureOnCommitCallbacks(execute=True),
        ):
            settled = _settle(
                SettleReviewInputs(
                    application_id=str(app.pk), outcome=outcome, stage=ProvisioningReviewStage.RESEARCH, reason="test"
                )
            )

        assert settled is True
        send_email.delay.assert_called_once_with(str(app.provisioning_review.pk), ProvisioningReviewStatus.NEEDS_HUMAN)
        app.refresh_from_db()
        assert app.provisioning.active is False
        assert OAuthAccessToken.objects.filter(application=app).exists()
        assert CIMDProvisioningReview.objects.get(application=app).status == ProvisioningReviewStatus.NEEDS_HUMAN

    def test_a_decision_staff_made_is_kept(self):
        app = _make_app()
        CIMDProvisioningReview.objects.create(
            application=app, domain="example.com", status=ProvisioningReviewStatus.ACCEPTED
        )

        settled = settle_review(
            str(app.pk),
            status=ProvisioningReviewStatus.NEEDS_HUMAN,
            stage=ProvisioningReviewStage.RESEARCH,
            reason="late run",
        )

        assert settled is False
        assert CIMDProvisioningReview.objects.get(application=app).status == ProvisioningReviewStatus.ACCEPTED


class TestSendPartnerReviewEmail(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(override_settings(EMAIL_HOST="fake_host", EMAIL_ENABLED=True))

    def _review(
        self,
        status: ProvisioningReviewStatus,
        *,
        organization: Organization | None,
        message_written_for: Organization | None = None,
    ) -> CIMDProvisioningReview:
        app = _make_app()
        app.organization = organization
        app.save(update_fields=["organization"])
        written_for = message_written_for or organization
        return CIMDProvisioningReview.objects.create(
            application=app,
            domain="example.com",
            status=status,
            decided_at=timezone.now(),
            partner_message="Add a homepage to your metadata document.",
            run_log=[
                {
                    "step": "settled",
                    "status": str(status),
                    "partner_message": "Add a homepage to your metadata document.",
                    "organization_id": str(written_for.pk) if written_for else None,
                }
            ],
        )

    @parameterized.expand(
        [
            (ProvisioningReviewStatus.ACCEPTED, "oauth_app_provisioning_accepted"),
            (ProvisioningReviewStatus.REJECTED, "oauth_app_provisioning_rejected"),
            (ProvisioningReviewStatus.DECLINED, "oauth_app_provisioning_declined"),
            (ProvisioningReviewStatus.CHANGES_REQUESTED, "oauth_app_provisioning_changes_requested"),
            (ProvisioningReviewStatus.NEEDS_HUMAN, "oauth_app_provisioning_in_review"),
        ]
    )
    @patch("posthog.api.oauth.provisioning_review.EmailMessage")
    def test_emails_the_admins_of_the_owning_organization(self, status, template_name, MockEmailMessage) -> None:
        sent = mock_email_messages(MockEmailMessage)
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        User.objects.create_and_join(self.organization, "member@example.com", None)
        review = self._review(status, organization=self.organization)

        send_partner_review_email(str(review.pk), status)

        assert len(sent) == 1
        assert [recipient["raw_email"] for recipient in sent[0].to] == [self.user.email]
        assert sent[0].template_name == template_name
        assert sent[0].template_name in WORKFLOWS_TEMPLATE_ID_MAP
        assert "Add a homepage to your metadata document." in sent[0].html_body
        assert f"/settings/organization-oauth-apps/{review.application_id}" in sent[0].html_body

    @patch("posthog.api.oauth.provisioning_review.EmailMessage")
    def test_leaves_out_a_message_written_for_the_previous_organization(self, MockEmailMessage) -> None:
        sent = mock_email_messages(MockEmailMessage)
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        previous_owner = Organization.objects.create(name="Previous owner of the client ID")
        review = self._review(
            ProvisioningReviewStatus.DECLINED, organization=self.organization, message_written_for=previous_owner
        )

        send_partner_review_email(str(review.pk), ProvisioningReviewStatus.DECLINED)

        assert len(sent) == 1
        assert "Add a homepage to your metadata document." not in sent[0].html_body

    @parameterized.expand(
        [
            ("superseded_by_a_later_decision", ProvisioningReviewStatus.REJECTED, True),
            ("app_without_an_organization", ProvisioningReviewStatus.ACCEPTED, False),
        ]
    )
    @patch("posthog.api.oauth.provisioning_review.EmailMessage")
    def test_sends_nothing(self, _name, current_status, has_organization, MockEmailMessage) -> None:
        sent = mock_email_messages(MockEmailMessage)
        review = self._review(current_status, organization=self.organization if has_organization else None)

        send_partner_review_email(str(review.pk), ProvisioningReviewStatus.ACCEPTED)

        assert sent == []


class TestReviewStages(APIBaseTest):
    def test_research_retry_reuses_the_saved_evidence_without_searching_again(self):
        app = _make_app()
        saved = {"homepage": {"url": "https://example.com/", "reachable": True}}
        CIMDProvisioningReview.objects.create(application=app, domain="example.com", research_evidence=saved)

        with patch(
            "posthog.temporal.cimd_provisioning_review.research.scrape",
            side_effect=FirecrawlNotConfigured("must not be called"),
        ):
            result = _research(str(app.pk))

        assert result == StageResult(
            outcome=ReviewOutcome.NEEDS_HUMAN, stage=ProvisioningReviewStage.RESEARCH, reason=RESEARCH_DONE_REASON
        )
        assert CIMDProvisioningReview.objects.get(application=app).research_evidence == saved

    def test_research_without_firecrawl_hands_the_review_to_staff(self):
        app = _make_app()
        CIMDProvisioningReview.objects.create(application=app, domain="example.com")

        with (
            patch(
                "posthog.temporal.cimd_provisioning_review.research.scrape",
                side_effect=FirecrawlNotConfigured("no key"),
            ),
            pytest.raises(ApplicationError) as raised,
        ):
            _research(str(app.pk))

        assert raised.value.non_retryable is True


@pytest.mark.asyncio
async def test_workflow_hands_the_review_to_staff_when_research_keeps_failing():
    settled: list[SettleReviewInputs] = []

    @activity.defn(name="cimd-provisioning-review-research")
    async def research(inputs: CIMDProvisioningReviewInputs) -> StageResult:
        raise ApplicationError("Firecrawl is down", non_retryable=True)

    @activity.defn(name="cimd-provisioning-review-settle")
    async def settle(inputs: SettleReviewInputs) -> bool:
        settled.append(inputs)
        return True

    task_queue = str(uuid.uuid4())
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[CIMDProvisioningReviewWorkflow],
            activities=[research, settle],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            outcome = await env.client.execute_workflow(
                CIMDProvisioningReviewWorkflow.run,
                CIMDProvisioningReviewInputs(application_id="app-1"),
                id=str(uuid.uuid4()),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )

    assert outcome == ReviewOutcome.NEEDS_HUMAN
    assert [(s.outcome, s.stage) for s in settled] == [
        (ReviewOutcome.NEEDS_HUMAN, ProvisioningReviewStage.PIPELINE_FAILED)
    ]
