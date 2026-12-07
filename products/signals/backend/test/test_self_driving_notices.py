from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.integrations import IntegrationManager
from posthog.models.integration import Integration
from posthog.models.organization import OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User

from products.access_control.backend.models.access_control import AccessControl
from products.signals.backend.facade.notices import (
    ALL_STOPPED_CAPABILITIES,
    BILLING_SETTINGS_URL,
    DISCOVERY_STOPPED_CAPABILITIES,
    GITHUB_INTEGRATION_SETTINGS_URL,
    INBOX_REPORTS_URL,
    INBOX_SETTINGS_URL,
    ORGANIZATION_AI_SETTINGS_URL,
    SelfDrivingBlockerState,
    SelfDrivingNoticeCode,
    SelfDrivingStoppedCapability,
    _usage_limit_cache_key,
    build_self_driving_notices,
    can_confirm_github_disconnect_for_user,
    self_driving_notices,
)
from products.signals.backend.models import SignalReport, SignalSourceConfig, SignalTeamConfig
from products.signals.backend.quota import SelfDrivingAdmission, SelfDrivingQuotaGate
from products.signals.backend.trial.billing import TrialBillingStatus, TrialContinuation
from products.signals.backend.trial.models import SignalTrialGrant
from products.signals.backend.trial.policy import TrialRefused


class TestBuildSelfDrivingNotices(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "healthy_project",
                SelfDrivingBlockerState(),
                [],
            ),
            (
                "ai_consent_off_org_admin",
                SelfDrivingBlockerState(ai_consent_approved=False, can_edit_organization=True),
                [
                    (
                        SelfDrivingNoticeCode.AI_CONSENT_OFF,
                        ALL_STOPPED_CAPABILITIES,
                        ORGANIZATION_AI_SETTINGS_URL,
                        True,
                        "AI data processing is turned off",
                        "Approve AI data processing",
                    )
                ],
            ),
            (
                "ai_consent_off_member",
                SelfDrivingBlockerState(ai_consent_approved=False, can_edit_organization=False),
                [
                    (
                        SelfDrivingNoticeCode.AI_CONSENT_OFF,
                        ALL_STOPPED_CAPABILITIES,
                        ORGANIZATION_AI_SETTINGS_URL,
                        False,
                        "AI data processing is turned off",
                        "Approve AI data processing",
                    )
                ],
            ),
            (
                "ai_consent_off_locked",
                SelfDrivingBlockerState(ai_consent_approved=False, ai_consent_locked=True, can_edit_organization=True),
                [
                    (
                        SelfDrivingNoticeCode.AI_CONSENT_OFF,
                        ALL_STOPPED_CAPABILITIES,
                        ORGANIZATION_AI_SETTINGS_URL,
                        False,
                        "AI data processing is turned off",
                        "Approve AI data processing",
                    )
                ],
            ),
            (
                "github_disconnected_can_confirm",
                SelfDrivingBlockerState(
                    github_disconnected=True, can_confirm_github_disconnect=True, can_connect_github=False
                ),
                [
                    (
                        SelfDrivingNoticeCode.GITHUB_DISCONNECTED,
                        ALL_STOPPED_CAPABILITIES,
                        INBOX_REPORTS_URL,
                        True,
                        "GitHub was disconnected",
                        "confirm continuing without GitHub",
                    )
                ],
            ),
            (
                "github_disconnected_reconnect_only_member",
                SelfDrivingBlockerState(
                    github_disconnected=True, can_confirm_github_disconnect=False, can_connect_github=True
                ),
                [
                    (
                        SelfDrivingNoticeCode.GITHUB_DISCONNECTED,
                        ALL_STOPPED_CAPABILITIES,
                        GITHUB_INTEGRATION_SETTINGS_URL,
                        True,
                        "GitHub was disconnected",
                        "Reconnect GitHub",
                    )
                ],
            ),
            (
                "github_disconnected_reconnect_only_no_access",
                SelfDrivingBlockerState(
                    github_disconnected=True, can_confirm_github_disconnect=False, can_connect_github=False
                ),
                [
                    (
                        SelfDrivingNoticeCode.GITHUB_DISCONNECTED,
                        ALL_STOPPED_CAPABILITIES,
                        GITHUB_INTEGRATION_SETTINGS_URL,
                        False,
                        "GitHub was disconnected",
                        "Reconnect GitHub",
                    )
                ],
            ),
            (
                "usage_limit_trial_cost_add_payment",
                SelfDrivingBlockerState(
                    usage_limit_reason="cost_limit",
                    usage_limit_continuation="add_payment_method",
                    can_manage_billing=True,
                ),
                [
                    (
                        SelfDrivingNoticeCode.USAGE_LIMIT_REACHED,
                        ALL_STOPPED_CAPABILITIES,
                        BILLING_SETTINGS_URL,
                        True,
                        "free trial allowance",
                        "Add a payment method",
                    )
                ],
            ),
            (
                "usage_limit_trial_cost_increase_limit",
                SelfDrivingBlockerState(
                    usage_limit_reason="cost_limit",
                    usage_limit_continuation="increase_limit",
                    can_manage_billing=True,
                ),
                [
                    (
                        SelfDrivingNoticeCode.USAGE_LIMIT_REACHED,
                        ALL_STOPPED_CAPABILITIES,
                        BILLING_SETTINGS_URL,
                        True,
                        "free trial allowance",
                        "Increase your Self-driving spending limit",
                    )
                ],
            ),
            (
                "usage_limit_trial_reports_enable_paid",
                SelfDrivingBlockerState(
                    usage_limit_reason="report_limit",
                    usage_limit_continuation="enable_self_driving",
                    can_manage_billing=True,
                ),
                [
                    (
                        SelfDrivingNoticeCode.USAGE_LIMIT_REACHED,
                        ALL_STOPPED_CAPABILITIES,
                        BILLING_SETTINGS_URL,
                        True,
                        "free trial report limit",
                        "Enable paid Self-driving",
                    )
                ],
            ),
            (
                "usage_limit_trial_reports_no_billing_access_redacts_continuation",
                SelfDrivingBlockerState(
                    usage_limit_reason="report_limit",
                    usage_limit_continuation="enable_self_driving",
                    can_edit_organization=True,
                    can_manage_billing=False,
                ),
                [
                    (
                        SelfDrivingNoticeCode.USAGE_LIMIT_REACHED,
                        ALL_STOPPED_CAPABILITIES,
                        BILLING_SETTINGS_URL,
                        False,
                        "free trial report limit",
                        "Check your Self-driving billing",
                    )
                ],
            ),
            (
                "usage_limit_billing_spending",
                SelfDrivingBlockerState(
                    usage_limit_reason="billing_limit",
                    usage_limit_name="spending limit",
                    can_manage_billing=True,
                ),
                [
                    (
                        SelfDrivingNoticeCode.USAGE_LIMIT_REACHED,
                        ALL_STOPPED_CAPABILITIES,
                        BILLING_SETTINGS_URL,
                        True,
                        "Self-driving spending limit",
                        "Raise your Self-driving limit",
                    )
                ],
            ),
            (
                "usage_limit_flag_unavailable",
                SelfDrivingBlockerState(usage_limit_reason="flag_unavailable", can_manage_billing=True),
                [
                    (
                        SelfDrivingNoticeCode.USAGE_LIMIT_REACHED,
                        ALL_STOPPED_CAPABILITIES,
                        BILLING_SETTINGS_URL,
                        True,
                        "trial status could not be checked",
                        "Check your Self-driving billing",
                    )
                ],
            ),
            (
                "daily_report_limit_singular",
                SelfDrivingBlockerState(daily_report_limit_reached=True, daily_report_limit=1, can_edit_inbox=True),
                [
                    (
                        SelfDrivingNoticeCode.DAILY_REPORT_LIMIT_REACHED,
                        DISCOVERY_STOPPED_CAPABILITIES,
                        INBOX_SETTINGS_URL,
                        True,
                        "daily limit of 1 report.",
                        "Raise or clear the daily report limit",
                    )
                ],
            ),
            (
                "daily_report_limit_viewer",
                SelfDrivingBlockerState(daily_report_limit_reached=True, daily_report_limit=5, can_edit_inbox=False),
                [
                    (
                        SelfDrivingNoticeCode.DAILY_REPORT_LIMIT_REACHED,
                        DISCOVERY_STOPPED_CAPABILITIES,
                        INBOX_SETTINGS_URL,
                        False,
                        "daily limit of 5 reports.",
                        "Raise or clear the daily report limit",
                    )
                ],
            ),
        ]
    )
    def test_build_notices_matrix(
        self,
        _name: str,
        state: SelfDrivingBlockerState,
        expected: list[tuple[SelfDrivingNoticeCode, tuple[SelfDrivingStoppedCapability, ...], str, bool, str, str]],
    ) -> None:
        notices = build_self_driving_notices(state)
        assert len(notices) == len(expected)
        for notice, (code, stopped, url, can_act, message_fragment, action_fragment) in zip(
            notices, expected, strict=True
        ):
            assert notice.code == code
            assert notice.stopped == stopped
            assert notice.action.url == url
            assert notice.can_act is can_act
            assert message_fragment in notice.message
            assert action_fragment in notice.action.description


class TestSelfDrivingNotices(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save(update_fields=["level"])
        SignalTeamConfig.objects.get_or_create(team=self.team)
        SignalSourceConfig.objects.create(
            team=self.team, source_product="error_tracking", source_type="issue_created", enabled=True
        )

    @parameterized.expand(
        [
            ("healthy_member", "none", OrganizationMembership.Level.MEMBER, False, False, None, None, None, None, None),
            (
                "ai_consent_off_member",
                "ai_consent_off",
                OrganizationMembership.Level.MEMBER,
                False,
                False,
                SelfDrivingNoticeCode.AI_CONSENT_OFF,
                ORGANIZATION_AI_SETTINGS_URL,
                False,
                "AI data processing is turned off",
                "Approve AI data processing",
            ),
            (
                "ai_consent_off_admin",
                "ai_consent_off",
                OrganizationMembership.Level.ADMIN,
                False,
                False,
                SelfDrivingNoticeCode.AI_CONSENT_OFF,
                ORGANIZATION_AI_SETTINGS_URL,
                True,
                "AI data processing is turned off",
                "Approve AI data processing",
            ),
            (
                "github_disconnected_reconnect_only_member",
                "github_disconnected_required",
                OrganizationMembership.Level.MEMBER,
                False,
                False,
                SelfDrivingNoticeCode.GITHUB_DISCONNECTED,
                GITHUB_INTEGRATION_SETTINGS_URL,
                True,
                "GitHub was disconnected",
                "Reconnect GitHub",
            ),
            (
                "github_disconnected_reconnect_only_integration_viewer",
                "github_disconnected_required_integration_viewer",
                OrganizationMembership.Level.MEMBER,
                False,
                False,
                SelfDrivingNoticeCode.GITHUB_DISCONNECTED,
                GITHUB_INTEGRATION_SETTINGS_URL,
                False,
                "GitHub was disconnected",
                "Reconnect GitHub",
            ),
            (
                "github_disconnected_can_confirm",
                "github_disconnected_optional",
                OrganizationMembership.Level.MEMBER,
                False,
                False,
                SelfDrivingNoticeCode.GITHUB_DISCONNECTED,
                INBOX_REPORTS_URL,
                True,
                "GitHub was disconnected",
                "confirm continuing without GitHub",
            ),
            (
                "usage_limit_not_enforced",
                "usage_limit_unforced",
                OrganizationMembership.Level.ADMIN,
                False,
                True,
                None,
                None,
                None,
                None,
                None,
            ),
            (
                "usage_limit_trial_cost_admin_owner_only_billing",
                "usage_limit_cost_limit_continuation",
                OrganizationMembership.Level.ADMIN,
                False,
                False,
                SelfDrivingNoticeCode.USAGE_LIMIT_REACHED,
                BILLING_SETTINGS_URL,
                False,
                "free trial allowance",
                "Check your Self-driving billing",
            ),
            (
                "usage_limit_trial_cost_billing_manager",
                "usage_limit_cost_limit_continuation",
                OrganizationMembership.Level.OWNER,
                False,
                True,
                SelfDrivingNoticeCode.USAGE_LIMIT_REACHED,
                BILLING_SETTINGS_URL,
                True,
                "free trial allowance",
                "Increase your Self-driving spending limit",
            ),
            (
                "usage_limit_billing_owner",
                "usage_limit_billing",
                OrganizationMembership.Level.OWNER,
                False,
                True,
                SelfDrivingNoticeCode.USAGE_LIMIT_REACHED,
                BILLING_SETTINGS_URL,
                True,
                "Self-driving spending limit",
                "Raise your Self-driving limit",
            ),
            (
                "usage_limit_trial_refused_flag_unavailable",
                "usage_limit_refused",
                OrganizationMembership.Level.OWNER,
                False,
                True,
                SelfDrivingNoticeCode.USAGE_LIMIT_REACHED,
                BILLING_SETTINGS_URL,
                True,
                "trial status could not be checked",
                "Check your Self-driving billing",
            ),
            (
                "usage_limit_unexpected_error_fails_open",
                "usage_limit_error",
                OrganizationMembership.Level.OWNER,
                False,
                True,
                None,
                None,
                None,
                None,
                None,
            ),
            (
                "daily_report_limit_member",
                "daily_report_limit",
                OrganizationMembership.Level.MEMBER,
                False,
                False,
                SelfDrivingNoticeCode.DAILY_REPORT_LIMIT_REACHED,
                INBOX_SETTINGS_URL,
                True,
                "daily limit of 1 report.",
                "Raise or clear the daily report limit",
            ),
            (
                "daily_report_limit_inbox_viewer",
                "daily_report_limit",
                OrganizationMembership.Level.MEMBER,
                True,
                False,
                SelfDrivingNoticeCode.DAILY_REPORT_LIMIT_REACHED,
                INBOX_SETTINGS_URL,
                False,
                "daily limit of 1 report.",
                "Raise or clear the daily report limit",
            ),
        ]
    )
    def test_gate_and_permission_wiring(
        self,
        _name: str,
        scenario: str,
        membership_level: OrganizationMembership.Level,
        restrict_inbox_to_viewer: bool,
        billing_access: bool,
        expected_code: SelfDrivingNoticeCode | None,
        expected_url: str | None,
        expected_can_act: bool | None,
        expected_message_fragment: str | None,
        expected_action_fragment: str | None,
    ) -> None:
        self.organization_membership.level = membership_level
        self.organization_membership.save(update_fields=["level"])

        if restrict_inbox_to_viewer or scenario == "github_disconnected_required_integration_viewer":
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save(update_fields=["available_product_features"])
        if restrict_inbox_to_viewer:
            AccessControl.objects.create(team=self.team, resource="task", access_level="viewer")
        if scenario == "github_disconnected_required_integration_viewer":
            AccessControl.objects.create(team=self.team, resource="integration", access_level="viewer")

        if scenario == "ai_consent_off":
            self.organization.is_ai_data_processing_approved = False
            self.organization.save(update_fields=["is_ai_data_processing_approved"])
            self.team.refresh_from_db()

        github_optional = scenario == "github_disconnected_optional"
        if scenario in (
            "github_disconnected_required",
            "github_disconnected_required_integration_viewer",
            "github_disconnected_optional",
        ):
            integration = Integration.objects.create(team=self.team, kind="github", integration_id="removed")
            IntegrationManager.github.oauth.delete(self.team.id, integration.id)

        if scenario == "daily_report_limit":
            SignalTeamConfig.objects.filter(team=self.team).update(max_reports_per_day=1)
            SignalReport.objects.create(
                team=self.team,
                status=SignalReport.Status.READY,
                first_visible_at=timezone.now(),
            )

        grant = None
        billing_status = TrialBillingStatus(ready=True, continuation=TrialContinuation.LIMIT)
        admission_result: SelfDrivingAdmission | Exception = SelfDrivingAdmission(
            team=self.team,
            gate=SelfDrivingQuotaGate(limited=False, enforced=False),
        )
        if scenario == "usage_limit_unforced":
            admission_result = SelfDrivingAdmission(
                team=self.team,
                gate=SelfDrivingQuotaGate(limited=True, enforced=False),
                reason="billing_limit",
            )
        elif scenario == "usage_limit_cost_limit_continuation":
            grant = SignalTrialGrant.objects.for_team(self.team.id, canonical=True).create(
                team_id=self.team.id,
                organization_id=self.organization.id,
                claimed_by_id=self.user.pk,
                allowance_microusd=0,
                report_limit=1,
            )
            admission_result = SelfDrivingAdmission(
                team=self.team,
                gate=SelfDrivingQuotaGate(limited=True, enforced=True),
                reason="cost_limit",
            )
        elif scenario == "usage_limit_billing":
            admission_result = SelfDrivingAdmission(
                team=self.team,
                gate=SelfDrivingQuotaGate(limited=True, enforced=True),
                reason="billing_limit",
            )
        elif scenario == "usage_limit_refused":
            admission_result = TrialRefused("flag_unavailable")
        elif scenario == "usage_limit_error":
            admission_result = ValueError("Invalid isoformat string")

        def _fake_admission(*_args, **_kwargs) -> SelfDrivingAdmission:
            if isinstance(admission_result, Exception):
                raise admission_result
            return admission_result

        with (
            patch("products.signals.backend.github_optional.get_feature_flag_or_none", return_value=github_optional),
            patch("products.signals.backend.facade.notices.TrialPolicy.admission_grant", return_value=grant),
            patch("products.signals.backend.facade.notices.trial_billing_status", return_value=billing_status),
            patch(
                "products.signals.backend.facade.notices.prepare_self_driving_admission", side_effect=_fake_admission
            ),
            patch("products.signals.backend.facade.notices.self_driving_limit_name", return_value="spending limit"),
            patch("products.signals.backend.facade.notices._can_manage_billing", return_value=billing_access),
        ):
            notices = self_driving_notices(self.team, self.user)

        if expected_code is None:
            assert notices == []
            if scenario == "usage_limit_error":
                assert cache.get(_usage_limit_cache_key(self.team)) is None
            return

        assert len(notices) == 1
        notice = notices[0]
        assert notice.code == expected_code
        assert notice.action.url == expected_url
        assert notice.can_act is expected_can_act
        assert expected_message_fragment is not None
        assert expected_message_fragment in notice.message
        assert expected_action_fragment is not None
        assert expected_action_fragment in notice.action.description

    def test_usage_limit_snapshot_is_cached_across_status_polls(self) -> None:
        admission = SelfDrivingAdmission(
            team=self.team,
            gate=SelfDrivingQuotaGate(limited=True, enforced=True),
            reason="billing_limit",
        )
        with (
            patch("products.signals.backend.facade.notices.TrialPolicy.admission_grant", return_value=None),
            patch(
                "products.signals.backend.facade.notices.prepare_self_driving_admission", return_value=admission
            ) as prep,
            patch("products.signals.backend.facade.notices.self_driving_limit_name", return_value="spending limit"),
            patch("products.signals.backend.facade.notices._can_manage_billing", return_value=True),
        ):
            first = self_driving_notices(self.team, self.user)
            second = self_driving_notices(self.team, self.user)

        assert len(first) == 1
        assert second == first
        assert prep.call_count == 1
        cached = cache.get(_usage_limit_cache_key(self.team))
        assert type(cached) is dict
        assert cached == {
            "reason": "billing_limit",
            "limit_name": "spending limit",
            "continuation": None,
        }

    def test_child_environment_evaluates_scoped_permissions(self) -> None:
        child = Team.objects.create(organization=self.organization, parent_team=self.team)
        SignalTeamConfig.objects.create(team=child, max_reports_per_day=1)
        SignalReport.objects.create(
            team=child,
            status=SignalReport.Status.READY,
            first_visible_at=timezone.now(),
        )
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        AccessControl.objects.create(team=self.team, resource="task", access_level="editor")
        AccessControl.objects.create(team=child, resource="task", access_level="viewer")
        outsider = User.objects.create_and_join(self.organization, "outsider@example.com", None)
        AccessControl.objects.create(
            team=self.team, resource="project", resource_id=str(self.team.id), access_level="none"
        )

        with (
            patch("products.signals.backend.facade.notices.TrialPolicy.admission_grant", return_value=None),
            patch(
                "products.signals.backend.facade.notices.prepare_self_driving_admission",
                return_value=SelfDrivingAdmission(team=child, gate=SelfDrivingQuotaGate(limited=False, enforced=False)),
            ),
        ):
            daily_notices = self_driving_notices(child, self.user, github_disconnected=False)
            disconnect_notices = self_driving_notices(
                child, outsider, github_disconnected=True, can_confirm_github_disconnect=False
            )

        assert [n.code for n in daily_notices] == [SelfDrivingNoticeCode.DAILY_REPORT_LIMIT_REACHED]
        assert daily_notices[0].can_act is False
        assert can_confirm_github_disconnect_for_user(child, self.user) is False
        assert any(
            n.code == SelfDrivingNoticeCode.GITHUB_DISCONNECTED and n.can_act is False for n in disconnect_notices
        )
