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

from products.access_control.backend.facade.api import (
    access_rules,
    replace_object_access_rules,
    set_resource_access_rule,
    set_terraform_lock,
)
from products.access_control.backend.facade.contracts import ObjectAccessRuleInput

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

    def _account_rules(self, policy: WorkloadTrustPolicy) -> list[tuple[str, str | None, str]]:
        membership = OrganizationMembership.objects.get(user=policy.service_account)
        rules = access_rules(
            team_id=self.team.id, resources=["project", "feature_flag", "dashboard", "notebook", "insight", "hog_flow"]
        )
        return sorted(
            (rule.resource, rule.resource_id, rule.access_level)
            for rule in rules
            if rule.organization_member_id == membership.id
        )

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
            replace_object_access_rules(
                team_id=self.team.id,
                resource="project",
                resource_id=str(self.team.id),
                rules=[ObjectAccessRuleInput(access_level=default_level)],
            )
        policy = self._policy()

        self._run(dry_run=False)

        policy.refresh_from_db()
        assert self._account_rules(policy) == ([("project", str(self.team.id), "member")] if expect_rule else [])

    def test_keeps_access_to_scoped_resources_that_rules_restrict(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": "Access control"}
        ]
        self.organization.save()
        set_resource_access_rule(team_id=self.team.id, resource="feature_flag", access_level="none")
        set_resource_access_rule(team_id=self.team.id, resource="notebook", access_level="none")
        # A stored scope that is no longer grantable never reaches a token, so it needs no rule.
        set_resource_access_rule(team_id=self.team.id, resource="hog_flow", access_level="none")
        replace_object_access_rules(
            team_id=self.team.id,
            resource="dashboard",
            resource_id="7",
            rules=[ObjectAccessRuleInput(access_level="none")],
        )
        # Rules for another member reach neither the new account nor its grants.
        set_resource_access_rule(
            team_id=self.team.id,
            resource="insight",
            access_level="viewer",
            organization_member_id=self.organization_membership.id,
        )
        replace_object_access_rules(
            team_id=self.team.id,
            resource="dashboard",
            resource_id="8",
            rules=[ObjectAccessRuleInput(access_level="none", organization_member_id=self.organization_membership.id)],
        )
        policy = self._policy(scopes=["feature_flag:write", "dashboard:read", "insight:write", "hog_flow:write"])

        self._run(dry_run=False)

        policy.refresh_from_db()
        assert self._account_rules(policy) == [
            ("dashboard", "7", "viewer"),
            ("feature_flag", None, "editor"),
        ]

    def test_waits_for_terraform_on_a_project_it_manages(self) -> None:
        replace_object_access_rules(
            team_id=self.team.id,
            resource="project",
            resource_id=str(self.team.id),
            rules=[ObjectAccessRuleInput(access_level="none")],
        )
        set_terraform_lock(team_id=self.team.id, enabled=True)
        policy = self._policy()

        result = backfill_policy_service_accounts(dry_run=False, log=lambda _: None)

        policy.refresh_from_db()
        assert policy.service_account is None
        assert list(result.failed) == [str(policy.id)]

    @parameterized.expand([("no_active_owner",), ("owner_outside_verified_domains",)])
    def test_starts_the_account_disabled_when_the_owner_could_not_use_the_tokens(self, case: str) -> None:
        if case == "no_active_owner":
            self.organization_membership.level = OrganizationMembership.Level.ADMIN
            self.organization_membership.save()
        else:
            OrganizationDomain.objects.create(
                organization=self.organization, domain="verified.example.com", verified_at=timezone.now()
            )
            self.organization.enforce_verified_domains = True
            self.organization.save()
        policy = self._policy()

        self._run(dry_run=False)

        policy.refresh_from_db()
        assert policy.enabled
        assert not policy.service_account.is_active
