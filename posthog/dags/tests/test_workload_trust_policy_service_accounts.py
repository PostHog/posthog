from typing import Any

from posthog.test.base import BaseTest

from django.utils import timezone

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.dags.workload_trust_policy_service_accounts import backfill_workload_trust_policy_service_accounts_job
from posthog.models import OrganizationMembership
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.user import UserType
from posthog.models.workload_trust_policy import WorkloadTrustPolicy
from posthog.service_accounts.operations import create_service_account
from posthog.workload_identity.service_account_backfill import backfill_policy_service_accounts
from posthog.workload_identity.test.fixtures import FAKE_WORKLOAD_PROVIDER, with_fake_workload_provider

OP_NAME = "backfill_workload_trust_policy_service_accounts_op"


@with_fake_workload_provider()
class TestBackfillWorkloadTrustPolicyServiceAccounts(BaseTest):
    def _policy(self, **overrides: Any) -> WorkloadTrustPolicy:
        fields = {
            "name": "Production deploys",
            "provider": FAKE_WORKLOAD_PROVIDER.key,
            "issuer": FAKE_WORKLOAD_PROVIDER.issuer,
            "subject_name": "acme/web",
            "subject": "1234",
            "scopes": ["annotation:write"],
            **overrides,
        }
        return WorkloadTrustPolicy.objects.for_team(self.team.id).create(team=self.team, **fields)

    def _set_access_control(self, available: bool) -> None:
        self.organization.available_product_features = (
            [{"key": AvailableFeature.ACCESS_CONTROL, "name": "Access control"}] if available else []
        )
        self.organization.save()

    def _run(self, **config: Any) -> None:
        result = backfill_workload_trust_policy_service_accounts_job.execute_in_process(
            run_config={"ops": {OP_NAME: {"config": config}}}
        )
        assert result.success

    @parameterized.expand(
        [
            ("short_name", "Production deploys", "Production deploys (Fake CI)"),
            ("long_name", "x" * 200, "x" * 140 + " (Fake CI)"),
        ]
    )
    def test_links_each_policy_without_one_to_a_new_service_account(
        self, _case: str, policy_name: str, expected_name: str
    ) -> None:
        unlinked = self._policy(name=policy_name)
        existing = create_service_account(self.organization, name="Existing account")
        linked = self._policy(subject="5678", service_account=existing.user)

        self._run(dry_run=False)

        unlinked.refresh_from_db()
        linked.refresh_from_db()
        account = unlinked.service_account
        assert account is not None
        assert account.type == UserType.SERVICE_ACCOUNT
        assert account.first_name == expected_name
        assert OrganizationMembership.objects.get(user=account).organization == self.organization
        assert linked.service_account == existing.user

    @parameterized.expand([("access_control", True), ("no_access_control", False)])
    def test_dry_run_flags_organizations_with_access_control_and_writes_nothing(
        self, _case: str, access_control: bool
    ) -> None:
        self._set_access_control(access_control)
        policy = self._policy()
        lines: list[str] = []

        result = backfill_policy_service_accounts(dry_run=True, log=lines.append)

        assert result.linked == (str(policy.id),)
        assert result.needs_review == ((str(policy.id),) if access_control else ())
        assert any("check the account's access" in line for line in lines) == access_control
        policy.refresh_from_db()
        assert policy.service_account is None
        assert not OrganizationMembership.objects.filter(
            organization=self.organization, user__type=UserType.SERVICE_ACCOUNT
        ).exists()

    @parameterized.expand([("no_active_owner",), ("owner_outside_verified_domains",), ("policy_disabled",)])
    def test_starts_the_account_disabled_when_its_tokens_could_not_be_used(self, case: str) -> None:
        if case == "no_active_owner":
            self.organization_membership.level = OrganizationMembership.Level.ADMIN
            self.organization_membership.save()
        elif case == "owner_outside_verified_domains":
            OrganizationDomain.objects.create(
                organization=self.organization, domain="verified.example.com", verified_at=timezone.now()
            )
            self.organization.enforce_verified_domains = True
            self.organization.save()
        policy = self._policy(enabled=case != "policy_disabled")

        self._run(dry_run=False)

        policy.refresh_from_db()
        assert policy.enabled == (case != "policy_disabled")
        assert policy.service_account is not None
        assert not policy.service_account.is_active
