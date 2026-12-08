from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership
from posthog.models.integration import Integration
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.models.access_control import AccessControl
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.cdp.backend.test.liquid_validate_fake import BROKEN_LIQUID, fake_liquid_validate_api
from products.workflows.backend.facade.contracts import TeamUtmDefaults
from products.workflows.backend.facade.writes import apply_email_utm_defaults
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.models.hog_flow_schedule import HogFlowSchedule
from products.workflows.backend.models.team_workflows_config import TeamWorkflowsConfig
from products.workflows.backend.models.workflow_proposal import WorkflowProposal
from products.workflows.backend.tests.api.test_hog_flow import (
    _SECRET_TEMPLATE_ID,
    _email_function_template,
    _secret_input_template,
    _valid_email_inputs,
)

TRIGGER = {
    "id": "trigger_node",
    "name": "trigger",
    "type": "trigger",
    "config": {"type": "event", "filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events"}]}},
}


def _email_action(**config: Any) -> dict[str, Any]:
    return {
        "id": "email_1",
        "name": "Send email",
        "type": "function_email",
        "config": {"template_id": "template-email", "inputs": _valid_email_inputs(), **config},
    }


class TestHogFlowUtmDefaults(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        sync_template_to_db(_email_function_template())
        TeamWorkflowsConfig.objects.update_or_create(
            team=self.team,
            defaults={"email_utm_tags_enabled": True, "email_utm_params": {"utm_source": "newsletter"}},
        )

    def _flow(self, name: str, status: str, origin_product: str | None = None, **email_config: Any) -> HogFlow:
        return HogFlow.objects.create(
            team=self.team,
            name=name,
            status=status,
            origin_product=origin_product,
            actions=[TRIGGER, _email_action(**email_config)],
        )

    def _email_config(self, flow: HogFlow) -> dict[str, Any]:
        flow.refresh_from_db()
        return next(a for a in flow.actions if a["type"] == "function_email")["config"]

    @parameterized.expand(
        [
            ("no choice made copies the team defaults", {}, True, {"utm_source": "newsletter"}),
            ("an explicit choice is kept", {"utm_tags_enabled": False}, False, None),
            (
                "values the caller supplied are kept",
                {"utm_params": {"utm_source": "partner"}},
                True,
                {"utm_source": "partner"},
            ),
        ]
    )
    def test_create_copies_team_defaults_into_new_email_steps(
        self, _name: str, email_config: dict, expected_on: bool, expected_params: dict | None
    ) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "New flow", "actions": [TRIGGER, _email_action(**email_config)]},
            format="json",
        )

        assert response.status_code == 201, response.json()
        config = self._email_config(HogFlow.objects.get(pk=response.json()["id"]))
        assert config["utm_tags_enabled"] is expected_on
        assert config.get("utm_params") == expected_params

    def test_test_invocation_leaves_existing_steps_without_team_defaults(self) -> None:
        created = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "Old flow", "actions": [TRIGGER, _email_action(utm_tags_enabled=False)]},
            format="json",
        )
        assert created.status_code == 201, created.json()
        flow = HogFlow.objects.get(pk=created.json()["id"])
        # A step saved before team defaults existed carries no UTM settings.
        flow.actions = [
            {**a, "config": {k: v for k, v in a["config"].items() if not k.startswith("utm_")}} for a in flow.actions
        ]
        flow.save()

        with patch(
            "products.workflows.backend.presentation.views.hog_flow.create_hog_flow_invocation_test"
        ) as mock_invoke:
            mock_invoke.return_value = MagicMock(status_code=200, json=lambda: {"status": "success"})
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows/{flow.id}/invocations/",
                {
                    "configuration": {"name": "Old flow", "actions": [TRIGGER, _email_action()]},
                    "globals": {"event": {"event": "$pageview", "distinct_id": "test-distinct-id"}},
                },
                format="json",
            )

        assert response.status_code == 200, response.json()
        actions = mock_invoke.call_args.kwargs["payload"]["configuration"]["actions"]
        email_config = next(a for a in actions if a["type"] == "function_email")["config"]
        assert "utm_tags_enabled" not in email_config
        assert "utm_params" not in email_config

    @parameterized.expand([("staging the draft", True), ("publishing", False)])
    def test_an_email_step_only_in_the_staged_draft_is_not_seeded(self, _name: str, stage_draft: bool) -> None:
        # The step was staged before the team turned on defaults, so it carries no UTM settings.
        email = _email_action()
        flow = HogFlow.objects.create(
            team=self.team,
            name="Live flow",
            status=HogFlow.State.ACTIVE,
            created_by=self.user,
            actions=[TRIGGER],
            draft={"actions": [TRIGGER, email]},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow.id}",
            {"actions": [TRIGGER, email], **({"stage_draft": True} if stage_draft else {})},
            format="json",
        )

        assert response.status_code == 200, response.json()
        flow.refresh_from_db()
        saved = ((flow.draft or {}).get("actions") if stage_draft else flow.actions) or []
        email_config = next(a for a in saved if a["type"] == "function_email")["config"]
        assert "utm_tags_enabled" not in email_config
        assert "utm_params" not in email_config

    @parameterized.expand([("tags on", True), ("tags off", False)])
    def test_a_utm_value_supplied_with_an_explicit_choice_survives_a_later_apply(self, _name: str, on: bool) -> None:
        created = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {
                "name": "New flow",
                "actions": [TRIGGER, _email_action(utm_tags_enabled=on, utm_params={"utm_source": "partner"})],
            },
            format="json",
        )
        assert created.status_code == 201, created.json()
        flow = HogFlow.objects.get(pk=created.json()["id"])

        applied = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/apply_utm_defaults",
            {"dry_run": False, "enable_where_off": False},
            format="json",
        )

        assert applied.status_code == 200, applied.json()
        config = self._email_config(flow)
        assert config["utm_tags_enabled"] is on
        assert config["utm_params"] == {"utm_source": "partner"}

    def test_apply_utm_defaults_previews_then_updates_only_emails_that_follow_the_defaults(self) -> None:
        legacy_draft = self._flow("Legacy draft", HogFlow.State.DRAFT)
        custom_live = self._flow(
            "Custom live",
            HogFlow.State.ACTIVE,
            utm_tags_enabled=True,
            utm_params={"utm_source": "partner"},
            utm_params_from_default=["utm_medium", "utm_campaign", "utm_content"],
        )
        sent_broadcast = self._flow("Sent broadcast", HogFlow.State.ACTIVE, origin_product="broadcasts")
        sent_broadcast_back_in_draft = self._flow(
            "Sent, then drafted", HogFlow.State.DRAFT, origin_product="broadcasts"
        )
        HogFlowBatchJob.objects.bulk_create(
            [
                HogFlowBatchJob(
                    team=self.team,
                    hog_flow=sent_broadcast_back_in_draft,
                    status="completed",
                    filters={},
                    variables={},
                )
            ]
        )
        scheduled_broadcast = self._flow("Scheduled broadcast", HogFlow.State.ACTIVE, origin_product="broadcasts")
        HogFlowSchedule.objects.create(
            team=self.team,
            hog_flow=scheduled_broadcast,
            rrule="FREQ=DAILY;COUNT=1",
            starts_at="2030-01-01T00:00:00Z",
            next_run_at=None,
        )
        sending_broadcast = self._flow("Recurring, mid-send", HogFlow.State.ACTIVE, origin_product="broadcasts")
        HogFlowSchedule.objects.create(
            team=self.team,
            hog_flow=sending_broadcast,
            rrule="FREQ=DAILY",
            starts_at="2030-01-01T00:00:00Z",
            next_run_at=None,
        )
        HogFlowBatchJob.objects.bulk_create(
            [HogFlowBatchJob(team=self.team, hog_flow=sending_broadcast, status="active", filters={}, variables={})]
        )
        archived = self._flow("Archived", HogFlow.State.ARCHIVED)
        legacy_version = legacy_draft.version

        preview = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/apply_utm_defaults", {"dry_run": True}, format="json"
        )

        assert preview.status_code == 200, preview.json()
        assert preview.json() == {
            "emails_updated": 0,
            "workflows_updated": 0,
            "active_workflows_updated": 0,
            "emails_turned_on": 0,
            "emails_off": 2,
            "workflows_failed": 0,
            "workflows_without_access": 0,
        }
        assert "utm_params" not in self._email_config(legacy_draft)

        applied = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/apply_utm_defaults",
            {"dry_run": False, "enable_where_off": True},
            format="json",
        )

        assert applied.status_code == 200, applied.json()
        assert applied.json()["emails_turned_on"] == 2
        legacy_config = self._email_config(legacy_draft)
        assert legacy_config["utm_tags_enabled"] is True
        assert legacy_config["utm_params"] == {"utm_source": "newsletter"}
        assert HogFlow.objects.get(pk=legacy_draft.pk).version == legacy_version + 1
        assert self._email_config(custom_live)["utm_params"] == {"utm_source": "partner"}
        assert "utm_params" not in self._email_config(sent_broadcast)
        assert "utm_params" not in self._email_config(sent_broadcast_back_in_draft)
        assert self._email_config(scheduled_broadcast)["utm_params"] == {"utm_source": "newsletter"}
        assert "utm_params" not in self._email_config(sending_broadcast)
        assert "utm_params" not in self._email_config(archived)

    def test_apply_reaches_a_live_email_whose_sender_became_unverified(self) -> None:
        sender = Integration.objects.create(
            team=self.team,
            kind="email",
            config={"email": "sender@posthog.com", "name": "Sender", "domain": "posthog.com", "verified": False},
        )
        live = self._flow("Live", HogFlow.State.ACTIVE)
        live.actions[1]["config"]["inputs"]["email"]["value"]["from"] = {"integrationId": sender.id}
        live.save()

        applied = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/apply_utm_defaults",
            {"dry_run": False, "enable_where_off": True},
            format="json",
        )

        assert applied.status_code == 200, applied.json()
        assert applied.json()["workflows_failed"] == 0
        assert self._email_config(live)["utm_params"] == {"utm_source": "newsletter"}

    def test_a_utm_value_changed_through_the_api_survives_a_later_apply(self) -> None:
        flow = self._flow(
            "Seeded",
            HogFlow.State.DRAFT,
            utm_tags_enabled=True,
            utm_params={"utm_source": "newsletter"},
            utm_params_from_default=["utm_source", "utm_medium", "utm_campaign", "utm_content"],
        )
        edited_email = _email_action(
            utm_tags_enabled=True,
            utm_params={"utm_source": "partner"},
            utm_params_from_default=["utm_source", "utm_medium", "utm_campaign", "utm_content"],
        )
        edited = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{flow.id}", {"actions": [TRIGGER, edited_email]}, format="json"
        )
        assert edited.status_code == 200, edited.json()
        TeamWorkflowsConfig.objects.filter(team=self.team).update(
            email_utm_params={"utm_source": "newsletter", "utm_medium": "mail"}
        )

        applied = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/apply_utm_defaults", {"dry_run": False}, format="json"
        )

        assert applied.status_code == 200, applied.json()
        assert self._email_config(flow)["utm_params"] == {"utm_source": "partner", "utm_medium": "mail"}

    def test_apply_utm_defaults_skips_workflows_the_user_cannot_edit(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ADVANCED_PERMISSIONS, "name": AvailableFeature.ADVANCED_PERMISSIONS},
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        editable = self._flow("Editable", HogFlow.State.DRAFT, utm_tags_enabled=True)
        restricted = self._flow("Restricted", HogFlow.State.DRAFT, utm_tags_enabled=True)
        AccessControl.objects.create(
            team=self.team, resource="hog_flow", resource_id=str(restricted.id), access_level="viewer"
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/apply_utm_defaults", {"dry_run": False}, format="json"
        )

        assert response.status_code == 200, response.json()
        assert response.json()["workflows_updated"] == 1
        assert response.json()["workflows_without_access"] == 1
        assert self._email_config(editable)["utm_params"] == {"utm_source": "newsletter"}
        assert "utm_params" not in self._email_config(restricted)

    def test_apply_utm_defaults_to_a_staged_draft_counts_it_as_not_live_and_requeues_its_proposal(self) -> None:
        following: dict[str, Any] = {
            "utm_tags_enabled": True,
            "utm_params_from_default": ["utm_source", "utm_medium", "utm_campaign", "utm_content"],
        }
        flow = self._flow(
            "Active with draft", HogFlow.State.ACTIVE, utm_params={"utm_source": "newsletter"}, **following
        )
        proposal = WorkflowProposal.objects.for_team(self.team.id).create(
            team=self.team,
            hog_flow=flow,
            title="Tag the source",
            rationale="Attribute clicks",
            content={"actions": [{"id": "email_1", "config": {"utm_params": {"utm_source": "proposal"}}}]},
            step_id="email_1",
            base_version=flow.version,
            status=WorkflowProposal.Status.APPROVED,
        )
        flow.draft = {"actions": [TRIGGER, _email_action(utm_params={"utm_source": "proposal"}, **following)]}
        flow.save(update_fields=["draft"])
        url = f"/api/projects/{self.team.id}/hog_flows/apply_utm_defaults"

        preview = self.client.post(url, {"dry_run": True}, format="json")

        assert preview.status_code == 200, preview.json()
        assert preview.json()["workflows_updated"] == 1
        assert preview.json()["active_workflows_updated"] == 0

        applied = self.client.post(url, {"dry_run": False}, format="json")

        assert applied.status_code == 200, applied.json()
        flow.refresh_from_db()
        assert flow.draft["actions"][1]["config"]["utm_params"] == {"utm_source": "newsletter"}
        stored = WorkflowProposal.objects.for_team(self.team.id).get(id=proposal.id)
        assert stored.status == WorkflowProposal.Status.SUGGESTED

    def test_apply_utm_defaults_keeps_the_secrets_of_a_draft_whose_other_inputs_are_incomplete(self) -> None:
        sync_template_to_db(_secret_input_template())
        webhook = {
            "id": "webhook_1",
            "name": "Notify",
            "type": "function",
            "config": {"template_id": _SECRET_TEMPLATE_ID, "inputs": {}},
        }
        flow = HogFlow.objects.create(
            team=self.team,
            name="Half-built draft",
            status=HogFlow.State.DRAFT,
            actions=[TRIGGER, _email_action(), webhook],
            encrypted_inputs={"webhook_1": {"api_key": {"value": "live-secret"}}},
        )

        applied = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/apply_utm_defaults",
            {"dry_run": False, "enable_where_off": True},
            format="json",
        )

        assert applied.status_code == 200, applied.json()
        assert applied.json()["workflows_updated"] == 1
        flow.refresh_from_db()
        assert self._email_config(flow)["utm_params"] == {"utm_source": "newsletter"}
        assert flow.encrypted_inputs["webhook_1"]["api_key"]["value"] == "live-secret"

    def test_apply_utm_defaults_keeps_live_and_staged_secrets_apart(self) -> None:
        sync_template_to_db(_secret_input_template())
        webhook = {
            "id": "webhook_1",
            "name": "Notify",
            "type": "function",
            "config": {"template_id": _SECRET_TEMPLATE_ID, "inputs": {"url": {"value": "https://example.com"}}},
        }
        flow = HogFlow.objects.create(
            team=self.team,
            name="Active with staged rotation",
            status=HogFlow.State.ACTIVE,
            actions=[TRIGGER, _email_action(), webhook],
            encrypted_inputs={"webhook_1": {"api_key": {"value": "live-secret"}}},
            draft={"actions": [TRIGGER, _email_action(), webhook]},
            draft_encrypted_inputs={"webhook_1": {"api_key": {"value": "staged-secret"}}},
        )

        applied = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/apply_utm_defaults",
            {"dry_run": False, "enable_where_off": True},
            format="json",
        )

        assert applied.status_code == 200, applied.json()
        assert applied.json()["active_workflows_updated"] == 1
        flow.refresh_from_db()
        assert self._email_config(flow)["utm_params"] == {"utm_source": "newsletter"}
        assert flow.encrypted_inputs["webhook_1"]["api_key"]["value"] == "live-secret"
        assert flow.draft_encrypted_inputs["webhook_1"]["api_key"]["value"] == "staged-secret"

    @parameterized.expand([("write scope", ["hog_flow:write"], 200), ("read scope", ["hog_flow:read"], 403)])
    def test_apply_utm_defaults_with_a_personal_api_key(self, _name: str, scopes: list[str], expected: int) -> None:
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="utm", user=self.user, secure_value=hash_key_value(key), scopes=scopes)

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_flows/apply_utm_defaults",
            {"dry_run": True},
            format="json",
            headers={"authorization": f"Bearer {key}"},
        )

        assert response.status_code == expected, response.json()

    @parameterized.expand(
        [
            ("archived", HogFlow.State.ARCHIVED, None, False),
            ("sent broadcast", HogFlow.State.ACTIVE, HogFlow.OriginProduct.BROADCASTS, False),
            ("sent broadcast back in draft", HogFlow.State.DRAFT, HogFlow.OriginProduct.BROADCASTS, True),
            ("deleted", None, None, False),
        ]
    )
    def test_apply_skips_a_workflow_that_left_scope_after_the_scan(
        self, _name: str, status: str | None, origin_product: str | None, ran: bool
    ) -> None:
        flow = self._flow("Changed mid-batch", HogFlow.State.ACTIVE)
        if ran:
            HogFlowBatchJob.objects.bulk_create(
                [HogFlowBatchJob(team=self.team, hog_flow=flow, status="completed", filters={}, variables={})]
            )
        if status is None:
            flow.delete()
        else:
            HogFlow.objects.filter(pk=flow.pk).update(status=status, origin_product=origin_product)

        result = apply_email_utm_defaults(
            team_id=self.team.id,
            user_id=self.user.id,
            hog_flow_id=flow.id,
            defaults=TeamUtmDefaults(enabled=True, params={"utm_source": "newsletter"}),
            enable_where_off=True,
            validate_live=lambda _state, actions: {"actions": actions},
            template_cache={},
        )

        assert result is None
        if status is not None:
            assert "utm_params" not in self._email_config(flow)

    @parameterized.expand(
        [
            ("the reload succeeds", None, 1),
            ("the reload fails once", [ConnectionError("redis down"), None], 2),
            ("the reload keeps failing", ConnectionError("redis down"), 2),
        ]
    )
    def test_apply_utm_defaults_reloads_workers_and_signals_editors_once_for_the_whole_apply(
        self, _name: str, reload_side_effect: Any, expected_reload_calls: int
    ) -> None:
        flows = [self._flow(f"Flow {i}", HogFlow.State.ACTIVE, utm_tags_enabled=True) for i in range(3)]

        with (
            patch(
                "products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers",
                side_effect=reload_side_effect,
            ) as mock_reload,
            patch("products.workflows.backend.presentation.views.hog_flow.publish_resources_edited") as mock_publish,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                applied = self.client.post(
                    f"/api/projects/{self.team.id}/hog_flows/apply_utm_defaults", {"dry_run": False}, format="json"
                )

        assert applied.status_code == 200, applied.json()
        assert applied.json()["workflows_updated"] == 3
        assert mock_reload.call_count == expected_reload_calls
        mock_reload.assert_called_with(team_id=self.team.id, hog_flow_ids=sorted(str(flow.id) for flow in flows))
        mock_publish.assert_called_once()
        assert sorted(edit[0] for edit in mock_publish.call_args.kwargs["edits"]) == sorted(
            str(flow.id) for flow in flows
        )

    def test_apply_utm_defaults_succeeds_on_active_workflow_with_stored_broken_email_liquid(self) -> None:
        template_response = self.client.post(
            f"/api/projects/{self.team.id}/messaging_templates/",
            {
                "name": "Broken Liquid email template",
                "content": {"email": {"subject": f"Hello {BROKEN_LIQUID}", "html": "<p>Hello</p>"}},
                "type": "email",
            },
            format="json",
        )
        assert template_response.status_code == 201, template_response.json()
        action = _email_action(
            utm_tags_enabled=True,
            template_uuid=template_response.json()["id"],
        )
        # Leave the stored body empty so _apply_email_template_content materializes the broken Liquid
        # from the saved MessageTemplate during apply_utm_defaults, ensuring the live-edit unchanged-input
        # exemption cannot satisfy this test if the utm_defaults_apply bypass is removed.
        action["config"]["inputs"]["email"]["value"] = {
            "to": "{{ person.properties.email }}",
            "from": "noreply@example.com",
        }
        flow = HogFlow.objects.create(
            team=self.team,
            name="Live flow with stored broken email liquid",
            status=HogFlow.State.ACTIVE,
            actions=[TRIGGER, action],
        )

        with fake_liquid_validate_api() as api:
            applied = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows/apply_utm_defaults", {"dry_run": False}, format="json"
            )

        assert applied.status_code == 200, applied.json()
        assert applied.json()["workflows_updated"] == 1
        assert api.received == []
        assert self._email_config(flow)["utm_params"] == {"utm_source": "newsletter"}
