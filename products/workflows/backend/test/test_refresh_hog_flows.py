import json
from copy import deepcopy
from io import StringIO
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import override_settings

from parameterized import parameterized

from posthog.hogql.compiler.bytecode_signing import sign_bytecode, verify_bytecode

from posthog.models import Team

from products.cdp.backend.api.test.test_hog_function_templates import MOCK_NODE_TEMPLATES
from products.cdp.backend.filters import RUNTIME_CONTRACT
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.cdp.backend.test.liquid_validate_fake import BROKEN_LIQUID, fake_liquid_validate_api
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_conversion_goal import HogFlowConversionGoal
from products.workflows.backend.models.hog_flow_revision import HogFlowRevision
from products.workflows.backend.presentation.views.hog_flow import _compile_conversion
from products.workflows.backend.services.conversion_goals import (
    goal_hash,
    pin_conversion_goal,
    record_conversion_goals,
    sign_stored_conversion_goals,
)

from common.hogvm.python.execute import execute_bytecode


class TestRefreshHogFlows(BaseTest):
    def setUp(self):
        super().setUp()

        # Create additional teams for testing
        self.team2 = Team.objects.create(organization=self.organization, name="Test Team 2")

        # Create HogFlows for testing with proper trigger actions
        with patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers"):
            trigger_config_1 = {
                "type": "event",
                "filters": {
                    "events": [{"id": "test_event_1", "name": "test_event_1", "type": "events"}],
                    "source": "events",
                },
            }
            self.hog_flow1 = HogFlow.objects.create(
                team=self.team,
                name="Test Flow 1",
                status=HogFlow.State.ACTIVE,
                description="Test Description 1",
                trigger=trigger_config_1,
                edges=[],
                actions=[{"id": "trigger_node", "name": "Trigger", "type": "trigger", "config": trigger_config_1}],
                version=1,
            )

            trigger_config_2 = {
                "type": "event",
                "filters": {
                    "events": [{"id": "test_event_2", "name": "test_event_2", "type": "events"}],
                    "source": "events",
                },
            }
            self.hog_flow2 = HogFlow.objects.create(
                team=self.team,
                name="Test Flow 2",
                status=HogFlow.State.DRAFT,
                description="Test Description 2",
                trigger=trigger_config_2,
                edges=[],
                actions=[{"id": "trigger_node", "name": "Trigger", "type": "trigger", "config": trigger_config_2}],
                version=1,
            )

            trigger_config_3 = {
                "type": "event",
                "filters": {
                    "events": [{"id": "test_event_3", "name": "test_event_3", "type": "events"}],
                    "source": "events",
                },
            }
            self.hog_flow3 = HogFlow.objects.create(
                team=self.team2,
                name="Test Flow 3",
                status=HogFlow.State.ACTIVE,
                description="Test Description 3",
                trigger=trigger_config_3,
                edges=[],
                actions=[{"id": "trigger_node", "name": "Trigger", "type": "trigger", "config": trigger_config_3}],
                version=1,
            )

            # Create archived flow - should also be processed
            trigger_config_archived = {
                "type": "event",
                "filters": {
                    "events": [{"id": "archived_event", "name": "archived_event", "type": "events"}],
                    "source": "events",
                },
            }
            self.archived_flow = HogFlow.objects.create(
                team=self.team,
                name="Archived Flow",
                status=HogFlow.State.ARCHIVED,
                description="Archived Flow Description",
                trigger=trigger_config_archived,
                edges=[],
                actions=[
                    {"id": "trigger_node", "name": "Trigger", "type": "trigger", "config": trigger_config_archived}
                ],
                version=1,
            )

    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_refresh_all_hog_flows(self, mock_reload):
        """Test refreshing all HogFlows across all teams."""

        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("refresh_hog_flows", stdout=out)

        # Should have refreshed all 4 flows (including archived)
        assert mock_reload.call_count == 4

        output = out.getvalue()
        self.assertIn("Found 4 HogFlows to process", output)
        self.assertIn("Processed: 4", output)
        self.assertIn("Updated: 4", output)
        self.assertIn("Errors: 0", output)

    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_refresh_by_team_id(self, mock_reload):
        """Test refreshing HogFlows for a specific team."""

        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("refresh_hog_flows", team_id=self.team.id, stdout=out)

        # Should have refreshed flows from team1 (hog_flow1, hog_flow2, archived_flow)
        assert mock_reload.call_count == 3

        output = out.getvalue()
        self.assertIn(f"Processing HogFlows for team: {self.team.id}", output)
        self.assertIn("Found 3 HogFlows to process", output)
        self.assertIn("Updated: 3", output)

    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_refresh_by_hog_flow_id(self, mock_reload):
        """Test refreshing a specific HogFlow by ID."""

        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("refresh_hog_flows", hog_flow_id=str(self.hog_flow1.id), stdout=out)

        # Should have refreshed only the specific flow
        assert mock_reload.call_count == 1

        output = out.getvalue()
        self.assertIn(f"Processing single HogFlow: {self.hog_flow1.id}", output)
        self.assertIn("Found 1 HogFlows to process", output)
        self.assertIn("Updated: 1", output)

    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_nonexistent_team_id(self, mock_reload):
        """Test handling of nonexistent team ID."""

        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("refresh_hog_flows", team_id=99999, stdout=out)

        assert mock_reload.call_count == 0

        output = out.getvalue()
        self.assertIn("Found 0 HogFlows to process", output)
        self.assertIn("No HogFlows found matching criteria", output)

    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_nonexistent_hog_flow_id(self, mock_reload):
        """Test handling of nonexistent HogFlow ID."""

        out = StringIO()
        # Use a valid UUID format that doesn't exist
        nonexistent_uuid = "00000000-0000-0000-0000-000000000000"
        with self.captureOnCommitCallbacks(execute=True):
            call_command("refresh_hog_flows", hog_flow_id=nonexistent_uuid, stdout=out)

        assert mock_reload.call_count == 0

        output = out.getvalue()
        self.assertIn("Found 0 HogFlows to process", output)
        self.assertIn("No HogFlows found matching criteria", output)

    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_page_size_option(self, mock_reload):
        """Test that the page_size option works correctly."""

        out = StringIO()
        # Set page size to 2, should process all flows but in multiple pages
        with self.captureOnCommitCallbacks(execute=True):
            call_command("refresh_hog_flows", page_size=2, stdout=out)

        # Should still refresh all 4 flows
        assert mock_reload.call_count == 4

        output = out.getvalue()
        # Should see multiple page processing messages
        self.assertIn("Processing page 1/2", output)
        self.assertIn("Processing page 2/2", output)
        self.assertIn("Processed: 4", output)
        self.assertIn("Updated: 4", output)

    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_error_handling(self, mock_reload):
        """Test error handling when a flow fails to save."""

        # Track which save calls we've seen
        save_call_count = [0]
        original_save = HogFlow.save
        test_instance = self

        def mock_save_method(self):
            save_call_count[0] += 1
            # Raise exception only for the first flow
            if self.id == test_instance.hog_flow1.id:
                raise Exception("Test exception")
            # Call original save for other flows
            return original_save(self)

        # Patch the save method
        with patch.object(HogFlow, "save", mock_save_method):
            out = StringIO()
            call_command("refresh_hog_flows", stdout=out)

            # Should have attempted to process all 4 flows
            # But only 3 should succeed
            output = out.getvalue()
            self.assertIn("Found 4 HogFlows to process", output)
            self.assertIn("Processed: 4", output)
            self.assertIn("Updated: 3", output)  # 3 successful
            self.assertIn("Errors: 1", output)  # 1 failure
            self.assertIn("Check logs for details on 1 errors encountered", output)

    def test_keeps_an_edit_made_to_a_workflow_while_the_run_is_in_progress(self):
        first_saved: list[str] = []
        save = HogFlow.save

        def turn_off_the_rest_once(flow: HogFlow, *args: Any, **kwargs: Any) -> None:
            save(flow, *args, **kwargs)
            if not first_saved:
                first_saved.append(str(flow.id))
                HogFlow.objects.exclude(id=flow.id).update(status=HogFlow.State.DRAFT)

        with patch.object(HogFlow, "save", turn_off_the_rest_once):
            call_command("refresh_hog_flows", stdout=StringIO())

        statuses = set(HogFlow.objects.exclude(id__in=first_saved).values_list("status", flat=True))
        assert statuses == {HogFlow.State.DRAFT}

    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_refuses_a_conditional_branch_carrying_event_filters(self, mock_reload):
        # Create a HogFlow with conditional branch that has filters but no bytecode
        actions = [
            {
                "id": "trigger_node",
                "name": "Trigger",
                "type": "trigger",
                "config": {
                    "type": "event",
                    "filters": {
                        "events": [{"id": "$pageview", "name": "$pageview", "type": "events"}],
                        "source": "events",
                        "actions": [],
                        "bytecode": ["_H", 1, 32, "$pageview", 32, "event", 1, 1, 11],
                    },
                },
            },
            {
                "id": "action_conditional_branch_test",
                "name": "Conditional branch",
                "type": "conditional_branch",
                "config": {
                    "conditions": [
                        {
                            "filters": {
                                "events": [{"id": "$pageview", "name": "$pageview", "type": "events"}],
                                "source": "events",
                                # Intentionally missing bytecode - should be regenerated
                                "properties": [
                                    {"key": "$browser", "type": "event", "value": "is_set", "operator": "is_set"}
                                ],
                            }
                        }
                    ]
                },
            },
            {"id": "exit_node", "name": "Exit", "type": "exit", "config": {"reason": "Default exit"}},
        ]

        edges = [
            {"to": "action_conditional_branch_test", "from": "trigger_node", "type": "continue"},
            {"to": "exit_node", "from": "action_conditional_branch_test", "type": "continue"},
        ]

        trigger = {
            "type": "event",
            "filters": {
                "events": [{"id": "$pageview", "name": "$pageview", "type": "events"}],
                "source": "events",
                "actions": [],
                "bytecode": ["_H", 1, 32, "$pageview", 32, "event", 1, 1, 11],
            },
        }

        # Create the flow with missing bytecode in conditional branch
        test_flow = HogFlow.objects.create(
            team=self.team,
            name="Test Flow with Missing Bytecode",
            status=HogFlow.State.ACTIVE,
            trigger=trigger,
            edges=edges,
            actions=actions,
            version=1,
        )

        # Verify that the conditional branch initially has no bytecode
        initial_actions = test_flow.actions
        conditional_branch = next(a for a in initial_actions if a["type"] == "conditional_branch")
        self.assertNotIn("bytecode", conditional_branch["config"]["conditions"][0]["filters"])

        out = StringIO()
        call_command("refresh_hog_flows", hog_flow_id=str(test_flow.id), stdout=out)

        # Refresh the flow from database
        test_flow.refresh_from_db()

        # The validator refuses event filters in a conditional, so the flow cannot be re-saved.
        branch = next(a for a in test_flow.actions if a["type"] == "conditional_branch")
        assert branch["config"]["conditions"][0]["filters"]["events"] == [
            {"id": "$pageview", "name": "$pageview", "type": "events"}
        ]

        output = out.getvalue()
        self.assertIn("Found 1 HogFlows to process", output)
        self.assertIn(f"workflow {test_flow.id}", output)
        self.assertIn("Updated: 0", output)
        self.assertIn("Errors: 1", output)

    def _unstamped(self, trigger_filters: dict[str, Any], conditions: list[dict[str, Any]] | None = None) -> HogFlow:
        trigger_config = {"type": "event", "filters": trigger_filters}
        actions: list[dict[str, Any]] = [
            {"id": "trigger_node", "name": "trigger", "type": "trigger", "config": trigger_config},
            {"id": "exit_node", "name": "exit", "type": "exit", "config": {}},
        ]
        if conditions is not None:
            actions.insert(
                1,
                {
                    "id": "branch",
                    "name": "branch",
                    "type": "conditional_branch",
                    "config": {"conditions": conditions},
                },
            )
        flow = HogFlow.objects.create(
            team=self.team,
            name="Saved before stamping",
            status="active",
            trigger=trigger_config,
            actions=actions,
            edges=[],
            exit_condition="exit_only_at_end",
        )
        return HogFlow.objects.get(pk=flow.pk)

    @parameterized.expand([("dry_run", True), ("real_run", False)])
    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_stamps_the_trigger_filters_of_a_workflow(self, _name, dry_run, mock_reload):
        flow = self._unstamped({"events": [{"id": "$pageview", "type": "events"}]})
        assert "bytecode_contract" not in (flow.trigger or {})["filters"]

        out = StringIO()
        call_command("refresh_hog_flows", hog_flow_id=str(flow.id), dry_run=dry_run, stdout=out)

        flow.refresh_from_db()
        stamped = (flow.trigger or {}).get("filters", {}).get("bytecode_contract")
        assert stamped == (None if dry_run else RUNTIME_CONTRACT)
        assert ("Dry run" in out.getvalue()) is dry_run
        assert ("Would update: 1" if dry_run else "Updated: 1") in out.getvalue()

    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_names_a_workflow_that_no_longer_validates(self, mock_reload):
        # A count alone cannot be acted on: the run has to say which workflow to look at.
        flow = self._unstamped({"properties": [{"type": "hogql", "key": "nosuch.thing"}]})

        out = StringIO()
        call_command("refresh_hog_flows", hog_flow_id=str(flow.id), stdout=out)

        flow.refresh_from_db()
        assert "bytecode_contract" not in (flow.trigger or {})["filters"]
        assert f"workflow {flow.id}" in out.getvalue()
        assert "Errors: 1" in out.getvalue()

    @parameterized.expand([("dry_run", True), ("real_run", False)])
    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_names_a_workflow_whose_draft_is_unsigned(self, _name, dry_run, mock_reload):
        flow = self._unstamped({"events": [{"id": "$pageview", "type": "events"}]})
        # Staged before signing: the refresh does not rewrite drafts, so it has to name them.
        unsigned_input = {"url": {"value": "https://example.com", "bytecode": ["_H", 1, 32, "https://example.com"]}}
        HogFlow.objects.filter(pk=flow.pk).update(
            draft={"actions": [{"id": "a", "config": {"inputs": unsigned_input}}]}
        )

        out = StringIO()
        call_command("refresh_hog_flows", hog_flow_id=str(flow.id), dry_run=dry_run, stdout=out)

        assert f"Unsigned draft: team {self.team.id}, workflow {flow.id}" in out.getvalue()
        assert "Drafts with unsigned bytecode: 1" in out.getvalue()

    @parameterized.expand(
        [
            # The draft secret must not reach the live store before a publish.
            ("active_flow_with_a_draft_secret", HogFlow.State.ACTIVE, "https://example.com", True),
            # Lenient validation keeps the invalid input, and nothing restores the stripped secret.
            ("draft_flow_with_an_invalid_input", HogFlow.State.DRAFT, "", False),
        ]
    )
    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_leaves_the_stored_secrets_unchanged(self, _name, status, url, has_draft, mock_reload):
        template = deepcopy(MOCK_NODE_TEMPLATES[0])
        template["id"] = "template-secret-webhook"
        template["inputs_schema"] = [
            {"key": "url", "type": "string", "label": "URL", "secret": False, "required": True},
            {"key": "api_key", "type": "string", "label": "API key", "secret": True, "required": False},
        ]
        sync_template_to_db(template)
        trigger_config = {"type": "event", "filters": {"events": [{"id": "$pageview", "type": "events"}]}}
        actions: list[dict[str, Any]] = [
            {"id": "trigger_node", "name": "trigger", "type": "trigger", "config": trigger_config},
            {
                "id": "action_1",
                "name": "webhook",
                "type": "function",
                "config": {"template_id": "template-secret-webhook", "inputs": {"url": {"value": url}}},
            },
        ]
        live_secrets = {"action_1": {"api_key": {"value": "fake-live-key"}}}
        draft_secrets = {"action_1": {"api_key": {"value": "fake-draft-key"}}} if has_draft else None
        flow = HogFlow.objects.create(
            team=self.team,
            name="Secret flow",
            status=status,
            trigger=trigger_config,
            edges=[{"from": "trigger_node", "to": "action_1", "type": "continue"}],
            actions=actions,
            encrypted_inputs=live_secrets,
            draft={"actions": actions} if has_draft else None,
            draft_encrypted_inputs=draft_secrets,
        )

        out = StringIO()
        call_command("refresh_hog_flows", hog_flow_id=str(flow.id), stdout=out)

        assert "Updated: 1" in out.getvalue()
        flow.refresh_from_db()
        live_values = {
            action_id: {key: value.get("value") for key, value in inputs.items()}
            for action_id, inputs in (flow.encrypted_inputs or {}).items()
        }
        assert live_values == {"action_1": {"api_key": "fake-live-key"}}
        assert flow.draft_encrypted_inputs == draft_secrets

    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_refreshes_a_live_workflow_whose_stored_liquid_is_broken(self, mock_reload):
        trigger_config = {"type": "event", "filters": {"events": [{"id": "$pageview", "type": "events"}]}}
        flow = HogFlow.objects.create(
            team=self.team,
            name="Stored broken liquid",
            status=HogFlow.State.ACTIVE,
            trigger=trigger_config,
            edges=[{"from": "trigger_node", "to": "action_1", "type": "continue"}],
            actions=[
                {"id": "trigger_node", "name": "trigger", "type": "trigger", "config": trigger_config},
                {
                    "id": "action_1",
                    "name": "webhook",
                    "type": "function",
                    "config": {
                        "template_id": "template-webhook",
                        "inputs": {
                            "url": {"value": "https://example.com/{event.event}"},
                            "body": {"value": {"event": BROKEN_LIQUID}, "templating": "liquid"},
                        },
                    },
                },
            ],
        )
        sync_template_to_db(MOCK_NODE_TEMPLATES[0])

        out = StringIO()
        with fake_liquid_validate_api() as api:
            call_command("refresh_hog_flows", hog_flow_id=str(flow.id), stdout=out)

        assert "Updated: 1" in out.getvalue()
        assert api.received == []
        flow.refresh_from_db()
        refreshed_url = execute_bytecode(
            flow.actions[1]["config"]["inputs"]["url"]["bytecode"],
            {"event": {"event": "$pageview"}},
        ).result
        assert refreshed_url == "https://example.com/$pageview"

    def _unsigned_conversion(self, event: str) -> dict[str, Any]:
        # A conversion compiled by a save before signing shipped: server bytecode, no signatures.
        conversion: dict[str, Any] = {
            "window_minutes": 60,
            "filters": [{"key": "plan", "value": "paid", "operator": "exact", "type": "person"}],
            "events": [{"filters": {"events": [{"id": event, "name": event, "type": "events"}]}}],
        }
        _compile_conversion(conversion, {"get_team": lambda: self.team, "team_id": self.team.id}, strict=True)
        stripped = json.loads(json.dumps(conversion))
        stripped.pop("bytecode_sig", None)
        for entry in stripped["events"]:
            entry["filters"].pop("bytecode_sig", None)
        return stripped

    @parameterized.expand([("dry_run", True), ("real_run", False)])
    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_signs_the_stored_goals_of_every_revision_and_names_the_rest(self, _name, dry_run, mock_reload):
        # Runs keep the goal they started with, so a goal of an older revision of a paused workflow still matches.
        flow = self.archived_flow
        other_team = Team.objects.create(organization=self.organization, name="Other team")
        # Filed under another team, so it signs nothing here and is named, without hiding this team's goals.
        misfiled = {"events": [["_H", 1, 32, "misfiled", 32, "event", 1, 1, 11]]}
        misfiled_row = HogFlowConversionGoal.objects.unscoped().create(
            team_id=flow.team_id,
            hog_flow=flow,
            goal_hash=goal_hash(misfiled),
            goal=misfiled,
            last_live_at=flow.updated_at,
        )
        HogFlowConversionGoal.objects.unscoped().filter(pk=misfiled_row.pk).update(team_id=other_team.id)
        current = self._unsigned_conversion("purchase")
        older = self._unsigned_conversion("signup")
        foreign = self._unsigned_conversion("trial")
        HogFlow.objects.filter(pk=flow.pk).update(conversion=current)
        HogFlowRevision.objects.unscoped().create(
            team_id=flow.team_id, hog_flow=flow, version=99, content={"conversion": older}
        )
        foreign_revision = HogFlowRevision.objects.unscoped().create(
            team_id=flow.team_id, hog_flow=flow, version=100, content={"conversion": foreign}
        )
        HogFlowRevision.objects.unscoped().filter(pk=foreign_revision.pk).update(team_id=other_team.id)
        record_conversion_goals(flow.team_id, flow.id, [current, older])
        foreign_goal = pin_conversion_goal(foreign)
        assert foreign_goal is not None
        foreign_row = HogFlowConversionGoal.objects.unscoped().create(
            team_id=flow.team_id,
            hog_flow=flow,
            goal_hash=goal_hash(foreign_goal),
            goal=foreign_goal,
            last_live_at=flow.updated_at,
        )
        # A goal no conversion of the workflow compiles to: its bytecode came from somewhere else.
        unknown = {"events": [["_H", 1, 32, "unknown", 32, "event", 1, 1, 11]]}
        unknown_row = HogFlowConversionGoal.objects.unscoped().create(
            team_id=flow.team_id,
            hog_flow=flow,
            goal_hash=goal_hash(unknown),
            goal=unknown,
            last_live_at=flow.updated_at,
        )

        out = StringIO()
        call_command("refresh_hog_flows", hog_flow_id=str(flow.id), dry_run=dry_run, stdout=out)

        rows = HogFlowConversionGoal.objects.unscoped().filter(hog_flow=flow, team_id=flow.team_id)
        rows = rows.exclude(pk__in=[unknown_row.pk, foreign_row.pk])
        assert rows.count() == 2
        for row in rows:
            event_signatures = row.goal.get("events_sigs") or [None] * len(row.goal["events"])
            signatures = [row.goal.get("properties_sig"), *event_signatures]
            programs = [row.goal["properties"], *row.goal["events"]]
            signed = [verify_bytecode(flow.team_id, p, sig) for p, sig in zip(programs, signatures, strict=True)]
            assert signed == [not dry_run] * len(programs), row.goal
        for team_id, row in ((flow.team_id, unknown_row), (flow.team_id, foreign_row), (other_team.id, misfiled_row)):
            assert f"Unsigned conversion goal left: team {team_id}, workflow {flow.id}, goal {row.id}" in out.getvalue()
        foreign_row.refresh_from_db()
        assert "events_sigs" not in foreign_row.goal
        assert f"Conversion goals {'to sign' if dry_run else 'signed'}: 2" in out.getvalue()
        assert "Conversion goals left unsigned: 3" in out.getvalue()

    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_re_signs_stored_goals_signed_with_a_retired_key(self, mock_reload):
        flow = self.archived_flow
        conversion = self._unsigned_conversion("purchase")
        HogFlow.objects.filter(pk=flow.pk).update(conversion=conversion)
        with override_settings(HOG_BYTECODE_SIGNING_KEYS=["old-key"]):
            record_conversion_goals(flow.team_id, flow.id, [conversion])
            call_command("refresh_hog_flows", hog_flow_id=str(flow.id), stdout=StringIO())

        with override_settings(HOG_BYTECODE_SIGNING_KEYS=["new-key", "old-key"]):
            call_command("refresh_hog_flows", hog_flow_id=str(flow.id), stdout=StringIO())

        row = HogFlowConversionGoal.objects.unscoped().get(hog_flow=flow)
        programs = [row.goal["properties"], *row.goal["events"]]
        signatures = [row.goal["properties_sig"], *row.goal["events_sigs"]]
        for program, signature in zip(programs, signatures, strict=True):
            assert verify_bytecode(flow.team_id, program, signature, keys=["new-key"]), row.goal

    def test_does_not_count_a_goal_signed_only_with_a_retired_key(self):
        flow = self.archived_flow
        conversion = self._unsigned_conversion("purchase")
        HogFlow.objects.filter(pk=flow.pk).update(conversion=conversion)
        record_conversion_goals(flow.team_id, flow.id, [conversion])
        goal = pin_conversion_goal(conversion)
        assert goal is not None
        # A lenient recompile that fails keeps the stored bytecode and the signature it already carried.
        retired_goal = {
            **goal,
            "properties_sig": sign_bytecode(flow.team_id, goal["properties"], ["old-key"]),
            "events_sigs": [sign_bytecode(flow.team_id, program, ["old-key"]) for program in goal["events"]],
        }

        with override_settings(HOG_BYTECODE_SIGNING_KEYS=["new-key", "old-key"]):
            result = sign_stored_conversion_goals(
                team_id=None,
                hog_flow_id=str(flow.id),
                signed_goals=lambda _team_id, _conversions: {goal_hash(goal): retired_goal},
                dry_run=False,
            )

        assert result.signed == 0
        assert [unsigned.hog_flow_id for unsigned in result.left_unsigned] == [flow.id]
        assert HogFlowConversionGoal.objects.unscoped().get(hog_flow=flow).goal == goal

    @patch("products.workflows.backend.models.hog_flow.hog_flow.reload_hog_flows_on_workers")
    def test_refuses_to_save_without_a_signing_key(self, mock_reload):
        with override_settings(HOG_BYTECODE_SIGNING_KEYS=[]):
            with self.assertRaises(CommandError):
                call_command("refresh_hog_flows", hog_flow_id=str(self.hog_flow1.id), stdout=StringIO())
        assert mock_reload.call_count == 0
