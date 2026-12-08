from typing import Any, cast
from uuid import uuid4

import pytest
from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.db import models
from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.tag import Tag
from posthog.models.tagged_item import TaggedItem
from posthog.paging import PageRequest
from posthog.test.warehouse_access import WAREHOUSE_ACCESS_CONTROL_FLAG

from products.access_control.backend.facade.testing import create_property_access_control
from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.models.access_control import AccessControl
from products.authorization.backend.facade.contracts import Subject
from products.customer_analytics.backend.facade import (
    api as facade,
    contracts,
)
from products.customer_analytics.backend.logic.custom_property_definitions import InvalidCustomPropertyOptions
from products.customer_analytics.backend.logic.custom_property_values import set_custom_property_value
from products.customer_analytics.backend.models import (
    Account,
    AccountRelationship,
    AccountRelationshipDefinition,
    CustomerTask,
    CustomPropertyDefinition,
    CustomPropertySource,
    CustomPropertyValue,
)
from products.customer_analytics.backend.models.account import AccountProperties
from products.customer_analytics.backend.models.team_scoped_test_base import TeamScopedTestMixin
from products.customer_analytics.backend.test.factories import create_account, saved_query_columns
from products.event_definitions.backend.facade.testing import create_property_definition
from products.notebooks.backend.models import Notebook, ResourceNotebook
from products.product_analytics.backend.facade.models import Insight


class TestCustomerAnalyticsFacade(BaseTest):
    def _uac(self) -> UserAccessControl:
        return UserAccessControl(user=self.user, team=self.team)

    def test_get_account_returns_contract_with_properties(self):
        account = create_account(
            team_id=self.team.id,
            name="Acme Corp",
            external_id="acme-123",
            _properties=AccountProperties(
                stripe_customer_id="cus_1",
            ).model_dump(mode="json"),
        )

        result = facade.get_account(self.team.id, account_id=str(account.id))

        assert isinstance(result, contracts.Account)
        assert result.id == account.id
        assert result.team_id == self.team.id
        assert result.external_id == "acme-123"
        assert result.name == "Acme Corp"
        assert result.properties.stripe_customer_id == "cus_1"

    def test_get_account_by_external_id_and_missing(self):
        create_account(team_id=self.team.id, name="Acme Corp", external_id="acme-123")

        assert facade.get_account(self.team.id, external_id="acme-123") is not None
        assert facade.get_account(self.team.id, external_id="nope") is None
        assert facade.get_account(self.team.id, account_id="not-a-uuid") is None
        assert facade.get_account(self.team.id) is None

    def test_get_account_ref_by_slack_channel_id(self):
        account = create_account(
            team_id=self.team.id,
            name="Acme Corp",
            external_id="acme-123",
            _properties={"slack_channel_id": "C123"},
        )
        create_account(team_id=self.team.id, name="No Channel", external_id="other-1")
        other_team = Team.objects.create(organization=self.organization, name="Other")
        create_account(team_id=other_team.id, name="Other Team Corp", _properties={"slack_channel_id": "C123"})

        ref = facade.get_account_ref_by_slack_channel_id(self.team.id, "C123")
        assert ref == contracts.AccountRef(id=str(account.id), name="Acme Corp", external_id="acme-123")
        assert facade.get_account_ref_by_slack_channel_id(self.team.id, "C999") is None
        assert facade.get_account_ref_by_slack_channel_id(self.team.id, "") is None

        # Two accounts claiming the same channel is a config error: attribution is ambiguous, so bail.
        create_account(team_id=self.team.id, name="Acme Duplicate", _properties={"slack_channel_id": "C123"})
        assert facade.get_account_ref_by_slack_channel_id(self.team.id, "C123") is None

    def test_get_account_context_data_bundles_tags_and_notes(self):
        ignored_at = timezone.now()
        account = create_account(team_id=self.team.id, name="Acme Corp", external_id="acme-123", ignored_at=ignored_at)
        tag = Tag.objects.create(name="enterprise", team_id=self.team.id)
        account.tagged_items.create(tag=tag)
        notebook = Notebook.objects.create(
            team=self.team,
            created_by=self.user,
            title="Q3 recap",
            visibility=Notebook.Visibility.INTERNAL,
        )
        ResourceNotebook.objects.create(notebook=notebook, account=account)

        data = facade.get_account_context_data(
            self.team.id, account_id=str(account.id), subject=Subject(user_id=self.user.pk)
        )

        assert isinstance(data, contracts.AccountContextData)
        assert data.name == "Acme Corp"
        assert data.ignored_at == ignored_at
        assert data.tags == ["enterprise"]
        assert data.notes == [contracts.AccountNote(title="Q3 recap", short_id=notebook.short_id)]

    def test_get_account_context_data_missing(self):
        assert (
            facade.get_account_context_data(self.team.id, external_id="missing", subject=Subject(user_id=self.user.pk))
            is None
        )

    @parameterized.expand([("object",), ("resource",)])
    def test_get_account_context_data_denied_returns_none(self, restriction):
        account = create_account(team_id=self.team.id, name="Acme Corp", external_id="acme-123")
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
        self.organization.save(update_fields=["available_product_features"])
        user = User.objects.create_and_join(self.organization, "limited-account@example.com", "testtest")
        membership = OrganizationMembership.objects.get(organization=self.organization, user=user)
        AccessControl.objects.create(
            team=self.team,
            organization_member=membership,
            resource="account" if restriction == "object" else "customer_analytics",
            resource_id=str(account.id) if restriction == "object" else None,
            access_level="none",
        )

        assert (
            facade.get_account_context_data(
                self.team.id,
                account_id=str(account.id),
                subject=Subject(user_id=user.pk),
            )
            is None
        )

    @parameterized.expand(
        [
            ("name", "acme", ["Acme Corp"]),
            ("external id", "globex-9", ["Globex"]),
            ("known email", "AP@Billing-Provider.example", ["Acme Corp"]),
            ("email domain of an address", "someone@acme.example", ["Acme Corp"]),
            ("bare email domain", "acme.example", ["Acme Corp"]),
            ("partial email domain", "acme.exa", ["Acme Corp"]),
            ("email domain with a leading at sign", "@acme.example", ["Acme Corp"]),
            ("partial website domain", "globex-corp.ex", ["Globex"]),
            ("website url", "https://www.globex-corp.example/pricing", ["Globex"]),
            ("address nobody owns", "someone@elsewhere.example", []),
        ]
    )
    def test_search_accounts_matches(self, _name: str, query: str, expected_names: list[str]):
        create_account(
            team_id=self.team.id,
            name="Acme Corp",
            external_id="acme-123",
            properties={"email_domains": ["acme.example"], "known_emails": ["ap@billing-provider.example"]},
        )
        create_account(
            team_id=self.team.id,
            name="Globex",
            external_id="globex-9",
            properties={"website_domain": "globex-corp.example"},
        )

        rows, count = facade.search_accounts(self.team.id, query, self._uac(), limit=10)

        assert count == len(expected_names)
        assert [r.name for r in rows] == expected_names
        assert all(isinstance(row, contracts.AccountRef) and isinstance(row.id, str) for row in rows)

    @patch(
        "products.customer_analytics.backend.logic.account_member_search.posthog_feature_flag_enabled",
        return_value=True,
    )
    @patch("products.customer_analytics.backend.logic.account_member_search.execute_hogql_query")
    def test_search_accounts_matches_eu_organization_member_email(
        self, mock_execute_hogql_query: MagicMock, _mock_feature_enabled: MagicMock
    ) -> None:
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        eu_organization_id = str(uuid4())
        account = create_account(
            team_id=self.team.id,
            name="EU member account",
            external_id=eu_organization_id,
        )
        mock_execute_hogql_query.return_value = MagicMock(results=[[eu_organization_id]])

        rows, count = facade.search_accounts(
            self.team.id,
            "member@eu.example",
            self._uac(),
            limit=10,
        )

        assert count == 1
        assert [row.id for row in rows] == [str(account.id)]

    def test_search_accounts_excludes_ignored_by_default(self):
        create_account(team_id=self.team.id, name="Acme Tracked")
        create_account(team_id=self.team.id, name="Acme Ignored", ignored_at=timezone.now())

        default_rows, default_count = facade.search_accounts(self.team.id, "acme", self._uac(), limit=10)
        all_rows, all_count = facade.search_accounts(self.team.id, "acme", self._uac(), limit=10, include_ignored=True)

        assert [row.name for row in default_rows] == ["Acme Tracked"]
        assert default_count == 1
        assert {row.name for row in all_rows} == {"Acme Tracked", "Acme Ignored"}
        assert all_count == 2

    def test_list_accounts_newest_first_with_count(self):
        create_account(team_id=self.team.id, name="First")
        create_account(team_id=self.team.id, name="Second")

        rows, count = facade.list_accounts(self.team.id, offset=0, limit=10, user_access_control=self._uac())

        assert count == 2
        assert {r.name for r in rows} == {"First", "Second"}

    def test_list_accounts_excludes_ignored_by_default(self):
        create_account(team_id=self.team.id, name="Tracked")
        create_account(team_id=self.team.id, name="Ignored", ignored_at=timezone.now())

        default_rows, default_count = facade.list_accounts(
            self.team.id, offset=0, limit=10, user_access_control=self._uac()
        )
        all_rows, all_count = facade.list_accounts(
            self.team.id, offset=0, limit=10, user_access_control=self._uac(), include_ignored=True
        )

        assert [row.name for row in default_rows] == ["Tracked"]
        assert default_count == 1
        assert {row.name for row in all_rows} == {"Tracked", "Ignored"}
        assert all_count == 2

    # -- External account API (CDP worker) --------------------------------

    def test_get_external_account_returns_verbatim_shape(self):
        account = create_account(
            team_id=self.team.id,
            name="Acme Corp",
            external_id="acme-1",
            _properties=AccountProperties(
                stripe_customer_id="cus_1",
            ).model_dump(mode="json"),
        )
        tag = Tag.objects.create(name="enterprise", team_id=self.team.id)
        account.tagged_items.create(tag=tag)

        result = facade.get_external_account(self.team.id, "acme-1")

        assert isinstance(result, contracts.ExternalAccount)
        assert result.id == str(account.id)
        assert result.external_id == "acme-1"
        assert result.name == "Acme Corp"
        assert result.ignored_at is None
        assert result.tags == ["enterprise"]
        assert result.properties == account.properties.model_dump(mode="json")
        assert result.properties["stripe_customer_id"] == "cus_1"

    def test_get_external_account_missing_and_other_team(self):
        create_account(team_id=self.team.id, name="Acme Corp", external_id="acme-1")
        other_team = Organization.objects.bootstrap(None, name="Other")[2]

        assert facade.get_external_account(self.team.id, "nope") is None
        assert facade.get_external_account(other_team.id, "acme-1") is None

    def test_update_external_account_not_found_returns_not_found(self):
        result = facade.update_external_account(
            self.team.id, "missing", relationship_assignments={}, tags=None, tags_mode="add"
        )
        assert result.account is None
        assert result.error == contracts.ExternalAccountUpdateError.NOT_FOUND

    def _create_csm_definition(self) -> AccountRelationshipDefinition:
        return AccountRelationshipDefinition.objects.for_team(self.team.id).create(team_id=self.team.id, name="CSM")

    def _active_relationships(self, account: Account):
        return AccountRelationship.objects.for_team(self.team.id).filter(account_id=account.id, ended_at__isnull=True)

    def test_update_external_account_assigns_relationship_and_resolves_email(self):
        definition = self._create_csm_definition()
        account = create_account(team_id=self.team.id, name="Acme Corp", external_id="acme-1")

        result = facade.update_external_account(
            self.team.id,
            "acme-1",
            relationship_assignments={str(definition.id): self.user.id},
            tags=None,
            tags_mode="add",
        )

        assert result.error is None
        assert result.account is not None
        assert result.account.relationships == {"CSM": [{"user_id": self.user.id, "email": self.user.email}]}
        assert list(self._active_relationships(account).values_list("user_id", flat=True)) == [self.user.id]

    def test_update_external_account_ends_assignment_with_none(self):
        definition = self._create_csm_definition()
        account = create_account(team_id=self.team.id, name="Acme Corp", external_id="acme-1")
        AccountRelationship.objects.for_team(self.team.id).create(
            team_id=self.team.id, definition=definition, account_id=account.id, user=self.user
        )

        result = facade.update_external_account(
            self.team.id, "acme-1", relationship_assignments={str(definition.id): None}, tags=None, tags_mode="add"
        )

        assert result.account is not None
        assert result.account.relationships == {}
        assert self._active_relationships(account).count() == 0

    def test_update_external_account_does_not_touch_properties(self):
        definition = self._create_csm_definition()
        account = create_account(
            team_id=self.team.id,
            name="Acme Corp",
            external_id="acme-1",
            _properties=AccountProperties(stripe_customer_id="cus_123").model_dump(mode="json"),
        )

        facade.update_external_account(
            self.team.id,
            "acme-1",
            relationship_assignments={str(definition.id): self.user.id},
            tags=None,
            tags_mode="add",
        )

        account.refresh_from_db()
        assert account.properties.stripe_customer_id == "cus_123"

    def test_update_external_account_rejects_non_member(self):
        definition = self._create_csm_definition()
        account = create_account(team_id=self.team.id, name="Acme Corp", external_id="acme-1")
        outsider = User.objects.create_and_join(Organization.objects.create(name="Outsiders"), "out@example.com", None)

        result = facade.update_external_account(
            self.team.id,
            "acme-1",
            relationship_assignments={str(definition.id): outsider.id},
            tags=None,
            tags_mode="add",
        )

        assert result.account is None
        assert result.error == contracts.ExternalAccountUpdateError.USER_NOT_IN_ORGANIZATION
        assert result.error_field == str(definition.id)
        assert self._active_relationships(account).count() == 0

    def test_update_external_account_invalid_properties(self):
        create_account(
            team_id=self.team.id,
            name="Acme Corp",
            external_id="acme-1",
            _properties={"not_a_real_property": "x"},
        )

        result = facade.update_external_account(
            self.team.id, "acme-1", relationship_assignments={"csm": self.user.id}, tags=None, tags_mode="add"
        )

        assert result.account is None
        assert result.error == contracts.ExternalAccountUpdateError.INVALID_PROPERTIES

    def test_update_external_account_tag_modes(self):
        create_account(team_id=self.team.id, name="Acme Corp", external_id="acme-1")

        added = facade.update_external_account(
            self.team.id, "acme-1", relationship_assignments={}, tags=["enterprise"], tags_mode="add"
        )
        assert added.account is not None and added.account.tags == ["enterprise"]

        added_more = facade.update_external_account(
            self.team.id, "acme-1", relationship_assignments={}, tags=["priority"], tags_mode="add"
        )
        assert added_more.account is not None and added_more.account.tags == ["enterprise", "priority"]

        replaced = facade.update_external_account(
            self.team.id, "acme-1", relationship_assignments={}, tags=["only"], tags_mode="set"
        )
        assert replaced.account is not None and replaced.account.tags == ["only"]

        removed = facade.update_external_account(
            self.team.id, "acme-1", relationship_assignments={}, tags=["only"], tags_mode="remove"
        )
        assert removed.account is not None and removed.account.tags == []

    def test_update_external_account_rolls_back_relationship_when_tags_fail(self):
        definition = self._create_csm_definition()
        account = create_account(team_id=self.team.id, name="Acme Corp", external_id="acme-1")

        with patch(
            "products.customer_analytics.backend.facade.api._apply_external_tags",
            side_effect=Exception("boom"),
        ):
            result = facade.update_external_account(
                self.team.id,
                "acme-1",
                relationship_assignments={str(definition.id): self.user.id},
                tags=["enterprise"],
                tags_mode="add",
            )

        assert result.account is None
        assert result.error == contracts.ExternalAccountUpdateError.UPDATE_FAILED
        assert self._active_relationships(account).count() == 0


class TestCustomerAnalyticsCRUDFacade(BaseTest):
    """Parity coverage for the presentation-wave CRUD functions the account/journey/
    profile-config viewsets call."""

    def _uac(self) -> UserAccessControl:
        return UserAccessControl(user=self.user, team=self.team)

    def _create_account_input(self, **kwargs) -> contracts.CreateAccountInput:
        kwargs.setdefault("name", "Acme Corp")
        return contracts.CreateAccountInput(**kwargs)

    def _create(self, *, allow_matching_properties: bool = False, **kwargs) -> contracts.AccountDetails:
        return facade.create_account_for_view(
            team=self.team,
            input=self._create_account_input(**kwargs),
            user=self.user,
            was_impersonated=False,
            allow_matching_properties=allow_matching_properties,
        )

    # --- Account create/update/delete ---

    def test_create_account_returns_view_and_persists(self):
        view = self._create(name="Acme", external_id="acme-1", properties={"stripe_customer_id": "cus_1"})

        assert isinstance(view, contracts.AccountDetails)
        assert view.name == "Acme"
        assert view.external_id == "acme-1"
        assert view.properties == {"stripe_customer_id": "cus_1"}
        assert view.created_by == self.user.id
        stored = Account.objects.unscoped().get(id=str(view.id))
        assert stored.team_id == self.team.id
        assert stored.created_by_id == self.user.id

    def test_create_account_empty_properties_serializes_as_empty_dict(self):
        view = self._create(name="Bare")
        assert view.properties == {}

    def test_create_account_sets_tags(self):
        view = self._create(name="Tagged", tags=["enterprise", "priority"])
        account = Account.objects.unscoped().get(id=str(view.id))
        assert sorted(TaggedItem.objects.for_object(account).values_list("tag__name", flat=True)) == [
            "enterprise",
            "priority",
        ]

    def test_create_account_duplicate_external_id_raises_conflict(self):
        self._create(name="First", external_id="dup")
        with self.assertRaises(facade.AccountConflictError):
            self._create(name="Second", external_id="dup")

    def test_create_account_invalid_properties_raises_validation_error(self):
        with self.assertRaises(facade.AccountPropertiesValidationError) as ctx:
            self._create(name="Bad", properties={"unknown_field": "x"})
        assert ctx.exception.messages  # non-empty field-error list

    def test_create_account_logs_activity(self):
        view = self._create(name="Logged")
        log = ActivityLog.objects.get(team_id=self.team.id, scope="Account", activity="created")
        assert log.item_id == str(view.id)

    def test_update_account_changes_name_and_tags(self):
        view = self._create(name="Before", tags=["old"])
        updated = facade.update_account_for_view(
            team_id=self.team.id,
            account_id=str(view.id),
            input=contracts.UpdateAccountInput(name="After", tags=["new"]),
            user_access_control=self._uac(),
            required_level="editor",
            organization_id=self.organization.id,
            user=self.user,
            was_impersonated=False,
        )
        assert updated.name == "After"
        assert updated.tags == ["new"]

    def test_update_account_unknown_raises_does_not_exist(self):
        with self.assertRaises(facade.Account_DoesNotExist):
            facade.update_account_for_view(
                team_id=self.team.id,
                account_id="00000000-0000-0000-0000-000000000000",
                input=contracts.UpdateAccountInput(name="x"),
                user_access_control=self._uac(),
                required_level="editor",
                organization_id=self.organization.id,
                user=self.user,
                was_impersonated=False,
            )

    def test_delete_account_removes_row(self):
        view = self._create(name="Doomed")
        task = CustomerTask.objects.for_team(self.team.id).create(
            team=self.team,
            account_id=view.id,
            name="Delete with account",
            assigned_to=self.user,
            created_by=self.user,
        )
        membership = OrganizationMembership.objects.get(organization=self.organization, user=self.user)
        AccessControl.objects.create(
            team=self.team,
            resource="customer_task",
            resource_id=str(task.id),
            access_level="editor",
            organization_member=membership,
        )
        facade.delete_account_for_view(
            team_id=self.team.id,
            account_id=str(view.id),
            user_access_control=self._uac(),
            required_level="editor",
            organization_id=self.organization.id,
            user=self.user,
            was_impersonated=False,
        )
        assert not Account.objects.unscoped().filter(id=str(view.id)).exists()
        assert not AccessControl.objects.filter(resource="customer_task", resource_id=str(task.id)).exists()

    def test_get_account_for_view_unknown_raises(self):
        with self.assertRaises(facade.Account_DoesNotExist):
            facade.get_account_for_view(
                team_id=self.team.id,
                account_id="00000000-0000-0000-0000-000000000000",
                user_access_control=self._uac(),
                required_level="viewer",
            )

    @parameterized.expand([("name", "acme"), ("email domain", "someone@acme.example")])
    def test_list_accounts_for_view_filters_by_search(self, _name: str, search: str):
        self._create(
            name="Acme Corp",
            external_id="acme-1",
            properties={"email_domains": ["acme.example"]},
            allow_matching_properties=True,
        )
        self._create(name="Globex", external_id="glx-9")
        page = facade.list_accounts_for_view(
            team_id=self.team.id, user_access_control=self._uac(), page=PageRequest(limit=10), search=search
        )
        assert page.count == 1
        assert [a.name for a in page.results] == ["Acme Corp"]

    # --- CustomerJourney ---

    def test_create_journey_returns_view_and_logs(self):
        insight = Insight.objects.create(team=self.team)
        view = facade.create_customer_journey(
            team_id=self.team.id,
            insight_id=insight.id,
            name="Onboarding",
            description="desc",
            organization_id=self.organization.id,
            user=self.user,
            was_impersonated=False,
        )
        assert isinstance(view, contracts.CustomerJourneyView)
        assert view.insight == insight.id
        assert view.created_by == self.user.id
        assert ActivityLog.objects.filter(team_id=self.team.id, scope="CustomerJourney", activity="created").exists()

    def test_create_journey_duplicate_insight_raises_conflict(self):
        insight = Insight.objects.create(team=self.team)
        kwargs = {
            "team_id": self.team.id,
            "insight_id": insight.id,
            "description": None,
            "organization_id": self.organization.id,
            "user": self.user,
            "was_impersonated": False,
        }
        facade.create_customer_journey(name="First", **kwargs)
        with self.assertRaises(facade.CustomerJourneyConflictError):
            facade.create_customer_journey(name="Second", **kwargs)

    def test_insight_belongs_to_team(self):
        insight = Insight.objects.create(team=self.team)
        assert facade.insight_belongs_to_team(self.team.id, insight.id)
        assert not facade.insight_belongs_to_team(self.team.id, insight.id + 9999)

    # --- CustomerProfileConfig ---

    def test_profile_config_create_update_delete_with_activity(self):
        created = facade.create_customer_profile_config(
            team_id=self.team.id,
            scope="person",
            content={"a": 1},
            sidebar={},
            organization_id=self.organization.id,
            user=self.user,
            was_impersonated=False,
        )
        assert isinstance(created, contracts.CustomerProfileConfigView)
        assert created.scope == "person"
        assert ActivityLog.objects.filter(
            team_id=self.team.id, scope="CustomerProfileConfig", activity="created"
        ).exists()

        updated = facade.update_customer_profile_config(
            team_id=self.team.id,
            config_id=str(created.id),
            fields={"content": {"a": 2}},
            organization_id=self.organization.id,
            user=self.user,
            was_impersonated=False,
        )
        assert updated is not None and updated.content == {"a": 2}

        assert facade.delete_customer_profile_config(
            team_id=self.team.id,
            config_id=str(created.id),
            organization_id=self.organization.id,
            user=self.user,
            was_impersonated=False,
        )
        assert ActivityLog.objects.filter(
            team_id=self.team.id, scope="CustomerProfileConfig", activity="deleted"
        ).exists()

    def test_profile_config_update_unknown_returns_none(self):
        assert (
            facade.update_customer_profile_config(
                team_id=self.team.id,
                config_id="00000000-0000-0000-0000-000000000000",
                fields={"scope": "person"},
                organization_id=self.organization.id,
                user=self.user,
                was_impersonated=False,
            )
            is None
        )


class TestCustomPropertyDefinitionOptionsFacade(TeamScopedTestMixin, BaseTest):
    OPTIONS = [
        {"label": "Red", "color": "preset-1"},
        {"label": "Blue", "color": "preset-2"},
    ]

    def setUp(self):
        super().setUp()
        self.account = create_account(team_id=self.team.id)

    def _create_select(self, options=None):
        return facade.create_custom_property_definition(
            team_id=self.team.id,
            name="Stage",
            description=None,
            display_type="select",
            is_big_number=False,
            options=self.OPTIONS if options is None else options,
            organization_id=self.organization.id,
            user=self.user,
            was_impersonated=False,
        )

    def _update(self, definition_id, **fields):
        return facade.update_custom_property_definition(
            team_id=self.team.id,
            definition_id=definition_id,
            fields=fields,
            organization_id=self.organization.id,
            user=self.user,
            was_impersonated=False,
        )

    def _set_value(self, definition_id, value, account_id=None):
        return set_custom_property_value(
            team_id=self.team.id,
            account_id=account_id or self.account.id,
            definition_id=definition_id,
            value=value,
        )

    def _values(self, definition_id):
        return CustomPropertyValue.objects.for_team(self.team.id).filter(definition_id=definition_id)

    def test_create_assigns_option_ids(self):
        view = self._create_select()

        assert view.options is not None
        assert [option.label for option in view.options] == ["Red", "Blue"]
        assert all(option.id for option in view.options)

    def test_create_select_without_options_raises(self):
        with pytest.raises(InvalidCustomPropertyOptions):
            self._create_select(options=[])

    def test_rename_backfills_active_and_historical_values(self):
        view = self._create_select()
        self._set_value(view.id, "Red")
        self._set_value(view.id, "Blue")  # supersedes: the "Red" row becomes historical

        self._update(
            view.id,
            options=[
                {"id": view.options[0].id, "label": "Crimson", "color": "preset-1"},
                {"id": view.options[1].id, "label": "Blue", "color": "preset-2"},
            ],
        )

        stored = list(self._values(view.id).order_by("created_at").values_list("value_str", "is_deleted"))
        assert stored == [("Crimson", True), ("Blue", False)]

    def test_removed_option_soft_deletes_active_values(self):
        view = self._create_select()
        self._set_value(view.id, "Red")

        updated = self._update(view.id, options=[{"id": view.options[1].id, "label": "Blue", "color": "preset-2"}])

        assert updated is not None and [option.label for option in updated.options] == ["Blue"]
        row = self._values(view.id).get()
        assert row.value_str == "Red"
        assert row.is_deleted is True

    def test_label_swap_between_options_does_not_cascade(self):
        view = self._create_select()
        other_account = create_account(team_id=self.team.id, name="Globex")
        self._set_value(view.id, "Red")
        self._set_value(view.id, "Blue", account_id=other_account.id)

        self._update(
            view.id,
            options=[
                {"id": view.options[0].id, "label": "Blue", "color": "preset-1"},
                {"id": view.options[1].id, "label": "Red", "color": "preset-2"},
            ],
        )

        by_account = {row.account_id: row.value_str for row in self._values(view.id)}
        assert by_account == {self.account.id: "Blue", other_account.id: "Red"}

    def test_converting_select_to_text_keeps_values_and_clears_options(self):
        view = self._create_select()
        self._set_value(view.id, "Red")

        updated = self._update(view.id, display_type="text")

        assert updated is not None and updated.options is None
        row = self._values(view.id).get()
        assert row.value_str == "Red"
        assert row.is_deleted is False


class TestCustomPropertySourceFacade(TeamScopedTestMixin, BaseTest):
    def setUp(self):
        super().setUp()
        saved_query_model = apps.get_model("data_modeling", "DataWarehouseSavedQuery")
        self.view = saved_query_model.objects.create(
            team=self.team,
            name="billing_view",
            query={"kind": "HogQLQuery", "query": "select 'acme' as org_id, '10' as mrr"},
            columns=saved_query_columns(["org_id", "mrr"]),
        )
        self.definition = CustomPropertyDefinition.objects.create(team=self.team, name="MRR")

    def _create(self, **overrides):
        kwargs: dict = {
            "team_id": self.team.id,
            "definition_id": self.definition.id,
            "saved_query_id": self.view.id,
            "source_column": "mrr",
            "key_column": "org_id",
            "is_enabled": True,
            "user": self.user,
        }
        kwargs.update(overrides)
        return facade.create_custom_property_source(**kwargs)

    def test_create_returns_contract(self):
        result = self._create()

        assert isinstance(result, contracts.CustomPropertySourceView)
        assert result.definition == self.definition.id
        assert result.saved_query == self.view.id
        assert result.source_column == "mrr"
        assert result.is_enabled is True
        assert result.id is not None
        assert CustomPropertySource.objects.for_team(self.team.id).filter(id=result.id).exists()

    def test_create_rejects_saved_query_from_another_team(self):
        saved_query_model = apps.get_model("data_modeling", "DataWarehouseSavedQuery")
        other_team = Team.objects.create(organization=self.organization, name="Other")
        other_view = saved_query_model.objects.create(team=other_team, name="other_view", columns={})

        with pytest.raises(facade.CustomPropertySourceValidationError):
            self._create(saved_query_id=other_view.id)

    def test_create_rejects_definition_from_another_team(self):
        other_team = Team.objects.create(organization=self.organization, name="Other")
        other_definition = CustomPropertyDefinition.objects.create(team=other_team, name="Other MRR")

        with pytest.raises(facade.CustomPropertySourceValidationError):
            self._create(definition_id=other_definition.id)

    def test_create_rejects_second_source_for_same_definition(self):
        self._create()

        with pytest.raises(facade.CustomPropertySourceValidationError):
            self._create()

    def test_update_reenable_resets_failure_streak_and_clears_error(self):
        source = self._create()
        CustomPropertySource.objects.filter(id=source.id).update(
            is_enabled=False, consecutive_failures=5, last_sync_error="boom"
        )

        result = facade.update_custom_property_source(
            team_id=self.team.id, source_id=source.id, fields={"is_enabled": True}
        )
        assert result is not None

        assert result.is_enabled is True
        assert result.consecutive_failures == 0
        assert result.last_sync_error is None

    def test_update_returns_none_for_missing_source(self):
        result = facade.update_custom_property_source(
            team_id=self.team.id, source_id=str(uuid4()), fields={"is_enabled": False}
        )
        assert result is None

    def test_delete_removes_source(self):
        source = self._create()

        assert facade.delete_custom_property_source(team_id=self.team.id, source_id=source.id) is True
        assert not CustomPropertySource.objects.for_team(self.team.id).filter(id=source.id).exists()

    @parameterized.expand([("enabled", True, True), ("disabled", False, False)])
    def test_create_enqueues_initial_account_property_sync(self, _name, is_enabled, expect_enqueued):
        with patch.object(facade, "current_app") as mock_app, self.captureOnCommitCallbacks(execute=True):
            self._create(is_enabled=is_enabled)

        if expect_enqueued:
            mock_app.send_task.assert_called_once_with(
                "customer_analytics.process_custom_property_sync",
                kwargs={"team_id": self.team.id, "saved_query_id": str(self.view.id)},
            )
        else:
            mock_app.send_task.assert_not_called()

    def test_reenabling_a_source_enqueues_an_initial_account_property_sync(self):
        source = self._create(is_enabled=False)

        with patch.object(facade, "current_app") as mock_app, self.captureOnCommitCallbacks(execute=True):
            facade.update_custom_property_source(team_id=self.team.id, source_id=source.id, fields={"is_enabled": True})

        mock_app.send_task.assert_called_once_with(
            "customer_analytics.process_custom_property_sync",
            kwargs={"team_id": self.team.id, "saved_query_id": str(self.view.id)},
        )

    @parameterized.expand(
        [
            ("noop", {}, False),
            ("already_enabled", {"is_enabled": True}, False),
            ("column_change", {"source_column": "org_id"}, True),
        ]
    )
    def test_update_enqueues_initial_sync_only_after_a_meaningful_change(self, _name, fields, expect_enqueued):
        source = self._create()

        with patch.object(facade, "current_app") as mock_app, self.captureOnCommitCallbacks(execute=True):
            facade.update_custom_property_source(team_id=self.team.id, source_id=source.id, fields=fields)

        if expect_enqueued:
            mock_app.send_task.assert_called_once()
        else:
            mock_app.send_task.assert_not_called()

    def _access_without_warehouse_view(
        self, resource: str = "warehouse_objects", resource_id: str | None = None
    ) -> contracts.CustomPropertyAccess:
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
        self.organization.save(update_fields=["available_product_features"])
        user = User.objects.create_and_join(self.organization, "no-warehouse@example.com", "testtest")
        membership = OrganizationMembership.objects.get(organization=self.organization, user=user)
        AccessControl.objects.create(
            team=self.team,
            organization_member=membership,
            resource=resource,
            resource_id=resource_id,
            access_level="none",
        )
        return contracts.CustomPropertyAccess(subject=Subject(user_id=user.pk))

    def test_create_account_source_on_a_view_the_caller_cannot_see_reads_as_not_found(self):
        with pytest.raises(facade.CustomPropertySourceValidationError, match="not found"):
            self._create(access=self._access_without_warehouse_view())

        assert not CustomPropertySource.objects.for_team(self.team.id).exists()

    def _view_with_restricted_table(self, sql: str) -> tuple[Any, contracts.CustomPropertyAccess]:
        credential = apps.get_model("warehouse_sources", "DataWarehouseCredential").objects.create(
            access_key="key", access_secret="secret", team=self.team
        )
        table = apps.get_model("warehouse_sources", "DataWarehouseTable").objects.create(
            name="restricted_billing",
            format="Parquet",
            team=self.team,
            credential=credential,
            url_pattern="s3://bucket/restricted/*",
            columns={"org_id": "String", "mrr": "String"},
        )
        view = apps.get_model("data_modeling", "DataWarehouseSavedQuery").objects.create(
            team=self.team,
            name="view_over_restricted",
            query={"kind": "HogQLQuery", "query": sql},
            columns=saved_query_columns(["org_id", "mrr"]),
        )
        return view, self._access_without_warehouse_view(resource="warehouse_table", resource_id=str(table.id))

    def test_create_account_source_requires_access_to_the_tables_the_view_reads(self):
        view, access = self._view_with_restricted_table("select org_id, mrr from restricted_billing")

        with patch(WAREHOUSE_ACCESS_CONTROL_FLAG, return_value=True), pytest.raises(facade.ResourceForbiddenError):
            self._create(saved_query_id=view.id, access=access)

        assert not CustomPropertySource.objects.for_team(self.team.id).exists()

    def _create_view(self, name: str, sql: str, columns: tuple[str, ...] = ("org_id", "mrr")) -> Any:
        return apps.get_model("data_modeling", "DataWarehouseSavedQuery").objects.create(
            team=self.team,
            name=name,
            query={"kind": "HogQLQuery", "query": sql},
            columns=saved_query_columns(list(columns)),
        )

    def test_create_account_source_refuses_a_view_that_reads_the_catalog_through_another_view(self):
        self._create_view(
            "catalog_view", "select table_name as org_id, column_name as mrr from system.information_schema.columns"
        )
        view = self._create_view("via_catalog", "select org_id, mrr from catalog_view")
        access = contracts.CustomPropertyAccess(subject=Subject(user_id=self.user.pk))

        with pytest.raises(facade.CustomPropertySourceValidationError, match="built when the query runs"):
            self._create(saved_query_id=view.id, access=access)

    @parameterized.expand(
        [
            ("columns_the_table_has", "select 'acme' as body", ("body",), "select body as org_id, body as mrr"),
            (
                "columns_the_table_lacks",
                "select 'acme' as org_id, '10' as mrr",
                ("org_id", "mrr"),
                "select org_id, mrr",
            ),
        ]
    )
    def test_create_account_source_refuses_a_view_reading_a_view_named_like_a_table_the_caller_cannot_read(
        self, _name, inner_sql, inner_columns, outer_select
    ):
        self._create_view("logs", inner_sql, columns=inner_columns)
        view = self._create_view("via_logs", f"{outer_select} from logs")
        access = self._access_without_warehouse_view(resource="logs")

        with pytest.raises(facade.ResourceForbiddenError):
            self._create(saved_query_id=view.id, access=access)

    def test_create_account_source_refuses_a_view_named_like_a_table_the_caller_cannot_read(self):
        logs_named_view = apps.get_model("data_modeling", "DataWarehouseSavedQuery").objects.create(
            team=self.team,
            name="logs",
            query={"kind": "HogQLQuery", "query": "select 'acme' as org_id, '10' as mrr"},
            columns=saved_query_columns(["org_id", "mrr"]),
        )
        access = self._access_without_warehouse_view(resource="logs")

        with pytest.raises(facade.ResourceForbiddenError):
            self._create(saved_query_id=logs_named_view.id, access=access)

    def test_create_account_source_refuses_a_view_whose_name_resolves_to_another_table(self):
        events_named_view = apps.get_model("data_modeling", "DataWarehouseSavedQuery").objects.create(
            team=self.team,
            name="events",
            query={"kind": "HogQLQuery", "query": "select 'acme' as org_id, '10' as mrr"},
            columns=saved_query_columns(["org_id", "mrr"]),
        )
        access = contracts.CustomPropertyAccess(subject=Subject(user_id=self.user.pk))

        with pytest.raises(facade.CustomPropertySourceValidationError, match="Rename the view"):
            self._create(saved_query_id=events_named_view.id, access=access)

    def test_create_account_source_requires_the_query_read_scope(self):
        access = contracts.CustomPropertyAccess(
            subject=Subject(user_id=self.user.pk), missing_scopes=frozenset({contracts.CUSTOM_PROPERTY_QUERY_SCOPE})
        )

        with pytest.raises(facade.ResourceForbiddenError):
            self._create(access=access)

    def _access_with_property_denied(self, property_name: str) -> contracts.CustomPropertyAccess:
        access = self._access_without_warehouse_view(resource="logs")
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL},
        ]
        self.organization.save(update_fields=["available_product_features"])
        create_property_access_control(
            team_id=self.team.pk,
            property_definition_id=create_property_definition(team_id=self.team.pk, name=property_name).id,
            access_level="none",
            organization_member_id=OrganizationMembership.objects.get(user__email="no-warehouse@example.com").id,
        )
        return access

    def test_create_account_source_checks_masked_properties_in_a_project_opted_in_to_the_new_events_table(self):
        events_view = apps.get_model("data_modeling", "DataWarehouseSavedQuery").objects.create(
            team=self.team,
            name="events_view",
            query={
                "kind": "HogQLQuery",
                "query": "select distinct_id as org_id, properties['private%2Evalue'] as mrr from events",
            },
            columns=saved_query_columns(["org_id", "mrr"]),
        )
        access = self._access_with_property_denied("private.value")

        with (
            patch("posthog.models.event.new_events_schema.project_opted_in_to_new_events_table", return_value=True),
            pytest.raises(facade.ResourceForbiddenError),
        ):
            self._create(saved_query_id=events_view.id, access=access)

    @parameterized.expand(
        [
            ("reads_the_property", "select distinct_id as org_id, properties.secret_field as mrr from events", True),
            ("skips_the_property", "select distinct_id as org_id, event as mrr from events", False),
        ]
    )
    def test_create_account_source_checks_properties_masked_for_the_caller(self, _name, sql, expect_denied):
        events_view = apps.get_model("data_modeling", "DataWarehouseSavedQuery").objects.create(
            team=self.team,
            name="events_view",
            query={"kind": "HogQLQuery", "query": sql},
            columns=saved_query_columns(["org_id", "mrr"]),
        )
        access = self._access_with_property_denied("secret_field")

        if not expect_denied:
            self._create(saved_query_id=events_view.id, access=access)
            return
        with pytest.raises(facade.ResourceForbiddenError):
            self._create(saved_query_id=events_view.id, access=access)

    @parameterized.expand(
        [
            ("column_change", True, {"source_column": "org_id"}, True),
            ("column_change_while_disabled", False, {"source_column": "org_id"}, True),
            ("disable_and_column_change", True, {"is_enabled": False, "source_column": "org_id"}, True),
            ("reenable", False, {"is_enabled": True}, True),
            ("disable", True, {"is_enabled": False}, False),
        ]
    )
    def test_update_account_source_requires_view_access_to_read_it(
        self, _name, initially_enabled, fields, expect_denied
    ):
        source = self._create(is_enabled=initially_enabled)
        access = self._access_without_warehouse_view()

        if not expect_denied:
            facade.update_custom_property_source(
                team_id=self.team.id, source_id=source.id, fields=fields, access=access
            )
            assert CustomPropertySource.objects.for_team(self.team.id).get(id=source.id).is_enabled is False
            return

        with pytest.raises(facade.ResourceForbiddenError):
            facade.update_custom_property_source(
                team_id=self.team.id, source_id=source.id, fields=fields, access=access
            )
        stored = CustomPropertySource.objects.for_team(self.team.id).get(id=source.id)
        assert (stored.is_enabled, stored.source_column) == (initially_enabled, "mrr")

    def test_external_batch_rejects_source_backed_definition(self):
        self._create()
        create_account(team_id=self.team.id, name="Acme", external_id="acme")

        result = facade.set_external_account_custom_properties(
            self.team.id, "acme", properties={str(self.definition.id): 100}
        )

        assert result.error == contracts.ExternalAccountCustomPropertiesError.SOURCE_MANAGED
        assert result.values is None

    def test_get_definition_carries_source(self):
        access = contracts.CustomPropertyAccess(subject=Subject(user_id=self.user.pk))
        view = facade.get_custom_property_definition(self.team.id, self.definition.id, access=access)
        assert view is not None
        assert view.source is None

        source = self._create()
        view = facade.get_custom_property_definition(self.team.id, self.definition.id, access=access)
        assert view is not None
        assert view.source is not None
        assert view.source.id == source.id
        assert view.source.source_column == "mrr"

    def test_manual_value_write_rejected_on_source_backed_definition(self):
        self._create()
        account = create_account(team_id=self.team.id, external_id="org_1")

        with pytest.raises(facade.CustomPropertyValueSourceManaged):
            facade.set_custom_property_value(self.team.id, account.id, self.definition.id, 42)


class AccountUpdateWriteTest(TeamScopedTestMixin, BaseTest):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            email="mgr@example.com", password=None, first_name="Mgr", is_email_verified=True
        )

    def test_update_account_replaces_properties_wholesale(self):
        account = create_account(
            team_id=self.team.pk,
            created_by=self.user,
            name="Acme",
            _properties={"sfdc_id": "001xx"},
        )
        facade.update_account(account, properties={"stripe_customer_id": "cus_123"})
        account.refresh_from_db()
        assert account.properties.sfdc_id is None
        assert account.properties.stripe_customer_id == "cus_123"

    def test_update_account_leaves_properties_untouched_when_not_passed(self):
        account = create_account(
            team_id=self.team.pk,
            created_by=self.user,
            name="Acme",
            _properties={"stripe_customer_id": "cus_123"},
        )

        facade.update_account(account, name="Renamed")

        account.refresh_from_db()
        assert account.name == "Renamed"
        assert account.properties.stripe_customer_id == "cus_123"

    def test_update_account_updates_name_and_external_id(self):
        account = create_account(team_id=self.team.pk, created_by=self.user, name="Old")
        facade.update_account(account, name="New", external_id="acme-1")
        account.refresh_from_db()
        assert account.name == "New"
        assert account.external_id == "acme-1"

    @patch.object(facade.current_app, "send_task")
    def test_update_account_enqueues_meeting_rematch_when_matching_changes(self, mock_send_task: MagicMock) -> None:
        account = create_account(team_id=self.team.pk, created_by=self.user, name="Acme")

        with self.captureOnCommitCallbacks(execute=True):
            facade.update_account(
                account,
                properties={"known_emails": ["jane@acme.com"]},
                allow_matching_updates=True,
            )

        mock_send_task.assert_any_call(
            "customer_analytics.rematch_account_meetings",
            kwargs={"team_id": self.team.pk, "account_id": str(account.id)},
        )


class AccountCapToFieldLengthTest(SimpleTestCase):
    @parameterized.expand([("name",), ("external_id",)])
    def test_caps_value_to_field_max_length(self, field_name):
        max_length = cast(models.CharField, Account._meta.get_field(field_name)).max_length
        assert max_length is not None
        result = facade._cap_to_field_length(field_name, "x" * (max_length + 50))
        assert result == "x" * max_length

    def test_leaves_value_within_limit_unchanged(self):
        assert facade._cap_to_field_length("name", "Acme") == "Acme"
