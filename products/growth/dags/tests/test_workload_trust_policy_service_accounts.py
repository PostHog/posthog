from typing import Any

from posthog.test.base import BaseTest

from parameterized import parameterized

from posthog.models import OrganizationMembership
from posthog.models.user import UserType
from posthog.models.workload_trust_policy import WorkloadTrustPolicy
from posthog.service_accounts.operations import create_service_account
from posthog.workload_identity.test.fixtures import FAKE_WORKLOAD_PROVIDER, with_fake_workload_provider

from products.access_control.backend.models.access_control import AccessControl
from products.growth.dags.workload_trust_policy_service_accounts import (
    backfill_workload_trust_policy_service_accounts_job,
)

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

    def test_dry_run_writes_nothing(self) -> None:
        policy = self._policy()

        self._run()

        policy.refresh_from_db()
        assert policy.service_account is None
        assert not OrganizationMembership.objects.filter(
            organization=self.organization, user__type=UserType.SERVICE_ACCOUNT
        ).exists()

    @parameterized.expand([("private_project", "none", True), ("open_project", None, False)])
    def test_keeps_access_to_a_private_project(self, _case: str, default_level: str | None, expect_rule: bool) -> None:
        if default_level:
            AccessControl.objects.create(
                team=self.team, resource="project", resource_id=str(self.team.id), access_level=default_level
            )
        policy = self._policy()

        self._run(dry_run=False)

        policy.refresh_from_db()
        rules = AccessControl.objects.filter(
            team=self.team, resource="project", organization_member__user=policy.service_account
        )
        assert [rule.access_level for rule in rules] == (["member"] if expect_rule else [])
