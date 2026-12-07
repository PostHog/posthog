from typing import Any

from unittest.mock import MagicMock, patch

from parameterized import parameterized

from posthog.schema import ProductIntentContext, ProductKey

from posthog.event_usage import EventSource
from posthog.models.product_intent.product_intent import ProductIntent
from posthog.redis import get_client

from products.replay_vision.backend.api.scanners.scanner_serializer import ReplayScannerSerializer
from products.replay_vision.backend.enqueue_claims import _scanner_key, _team_key
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerModel, ScannerType
from products.replay_vision.backend.scanner_draft.draft_result import (
    DraftError,
    ScannerDraft,
    UnrepresentableChosenScopeError,
)
from products.replay_vision.backend.tests.helpers import _VisionAPITestCase, create_experiment, unsynced_allowance


class TestScannerLifecycleTelemetry(_VisionAPITestCase):
    def test_create_reports_config_choices(self) -> None:
        # Launch dashboards read these config choices, so a dropped property or a silent non-fire
        # makes that read a lie. Asserted at the capture boundary, where the source tag lands.
        with patch("posthoganalytics.capture") as capture:
            resp = self.client.post(
                self.scanners_url,
                data={
                    "name": "telemetry-create",
                    "scanner_type": ScannerType.MONITOR,
                    "scanner_config": {"prompt": "did checkout complete?"},
                    "model": ScannerModel.GEMINI_3_8_FLASH,
                    "sampling_rate": 0.25,
                    "query": {"kind": "RecordingsQuery", "events": [{"id": "$pageview"}]},
                    "free_only": True,
                },
                format="json",
            )

        self.assertEqual(resp.status_code, 201, resp.json())
        created = [
            call for call in capture.call_args_list if call.kwargs.get("event") == "replay_vision_scanner_created"
        ]
        self.assertEqual(len(created), 1)
        properties = created[0].kwargs["properties"]
        self.assertEqual(properties["scanner_type"], ScannerType.MONITOR)
        self.assertEqual(properties["model"], ScannerModel.GEMINI_3_8_FLASH)
        self.assertEqual(properties["credits_per_observation"], 15)
        self.assertEqual(properties["sampling_rate"], 0.25)
        self.assertTrue(properties["has_filters"])
        self.assertFalse(properties["has_experiment_targeting"])
        self.assertTrue(properties["free_only"])
        self.assertFalse(properties["has_credit_limit"])
        self.assertTrue(properties["enabled"])
        self.assertEqual(properties["organization_id"], str(self.team.organization_id))
        # Session auth resolves to "web" (the app UI), MCP callers to "mcp".
        self.assertEqual(properties["source"], "web")

    def test_create_with_experiment_targeting_reports_a_filtered_scanner(self) -> None:
        # The population lives in experiment_targeting, not in query keys, so an experiment-scoped
        # scanner must not read as unfiltered on launch dashboards.
        experiment = create_experiment(self.team, "telemetry-targeting")
        with patch("posthoganalytics.capture") as capture:
            resp = self.client.post(
                self.scanners_url,
                data={
                    "name": "telemetry-targeting",
                    "scanner_type": ScannerType.MONITOR,
                    "scanner_config": {"prompt": "p"},
                    "model": ScannerModel.GEMINI_3_8_FLASH,
                    "experiment_targeting": {"experiment_id": experiment.id, "variant": None},
                    "query": {"kind": "RecordingsQuery", "filter_test_accounts": True},
                },
                format="json",
            )

        self.assertEqual(resp.status_code, 201, resp.json())
        created = [
            call for call in capture.call_args_list if call.kwargs.get("event") == "replay_vision_scanner_created"
        ]
        self.assertEqual(len(created), 1)
        properties = created[0].kwargs["properties"]
        self.assertTrue(properties["has_filters"])
        self.assertTrue(properties["has_experiment_targeting"])

    @parameterized.expand(
        [
            ("app", {}, "ai", "ai", "replay_filters"),
            ("wizard", {"HTTP_USER_AGENT": "posthog/wizard 1.2.3"}, "scratch", "wizard", "wizard"),
        ]
    )
    def test_create_reports_how_the_scanner_was_built(
        self, _name: str, headers: dict[str, Any], claimed: str, expected: str, expected_entry_point: str
    ) -> None:
        # A metric comparing AI-built against hand-built scanners needs to know how the form was filled.
        #
        # Only the app has a form, so a caller that has none reports its surface instead of what it
        # claims. Resolved from a real user agent, since the question is whether a caller's surface
        # reaches the serializer at all — a patched source asserts only that the branch exists.
        with patch("posthoganalytics.capture") as capture:
            resp = self.client.post(
                self.scanners_url,
                data={
                    "name": f"telemetry-method-{_name}",
                    "scanner_type": ScannerType.MONITOR,
                    "scanner_config": {"prompt": "did checkout complete?"},
                    "model": ScannerModel.GEMINI_3_8_FLASH,
                    "creation_method": claimed,
                    "entry_point": "replay_filters",
                },
                format="json",
                **headers,
            )

        self.assertEqual(resp.status_code, 201, resp.json())
        created = [
            call for call in capture.call_args_list if call.kwargs.get("event") == "replay_vision_scanner_created"
        ]
        self.assertEqual(created[0].kwargs["properties"]["creation_method"], expected)
        # An entry point experiment compares creation by the surface the person started from, so only
        # the app can claim one: any other caller reports itself, whatever it sends.
        self.assertEqual(created[0].kwargs["properties"]["entry_point"], expected_entry_point)
        # Telemetry only: it must not reach the model, whose constructor would reject it.
        scanner = ReplayScanner.objects.get(id=resp.json()["id"])
        self.assertFalse(hasattr(scanner, "creation_method"))
        self.assertFalse(hasattr(scanner, "entry_point"))

    def test_create_without_a_request_reports_the_declared_surface(self) -> None:
        # Max reaches the serializer directly, so there is no request to derive a surface from and
        # nothing would be reported at all. It declares one in the context instead, the same way it
        # passes `user`. Left unattributed, its scanners land in the same bucket as the app's.
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        serializer = ReplayScannerSerializer(
            data={
                "name": "telemetry-surface-max",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "did checkout complete?"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
            },
            context={
                "get_team": lambda: self.team,
                "user": self.user,
                "event_source": EventSource.POSTHOG_AI,
            },
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        with patch("posthoganalytics.capture") as capture:
            serializer.save()

        created = [
            call for call in capture.call_args_list if call.kwargs.get("event") == "replay_vision_scanner_created"
        ]
        self.assertEqual(created[0].kwargs["properties"]["creation_method"], "posthog_ai")

    def test_update_ignores_how_the_scanner_was_built(self):
        # The UI PATCHes the whole form back, so an edit resends this. A scanner is built once, and
        # an unpopped value would land in the edit diff and report a change that never happened.
        scanner = self._create_scanner()

        with patch("posthoganalytics.capture") as capture:
            resp = self.client.patch(
                f"{self.scanners_url}{scanner.id}/",
                data={"name": "renamed", "creation_method": "template", "entry_point": "replay_filters"},
                format="json",
            )

        self.assertEqual(resp.status_code, 200, resp.json())
        edited = [call for call in capture.call_args_list if call.kwargs.get("event") == "replay_vision_scanner_edited"]
        self.assertNotIn("creation_method", edited[0].kwargs["properties"])
        self.assertNotIn("entry_point", edited[0].kwargs["properties"])

    @parameterized.expand(
        [
            ("disable", True, False, "replay_vision_scanner_disabled"),
            ("enable", False, True, "replay_vision_scanner_enabled"),
        ]
    )
    def test_enabled_transition_reports_once(self, _name: str, before: bool, after: bool, event: str) -> None:
        # A pure enable/disable toggle fires the transition event only, not the config-edit event.
        scanner = self._create_scanner(enabled=before)
        with patch("products.replay_vision.backend.api.scanners.scanner_serializer.report_user_action") as report:
            resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"enabled": after}, format="json")

        self.assertEqual(resp.status_code, 200, resp.json())
        report.assert_called_once()
        self.assertEqual(report.call_args.args[1], event)

    @parameterized.expand(
        [
            ("turning_off_records_manual", True, None, False, False, 200, False, "manual"),
            ("turning_on_clears_the_reason", False, "creator_lost_access", False, True, 200, True, None),
            # The form PATCHes `enabled: false` back on every save; that must not hide why the sweep turned it off.
            (
                "saving_an_off_scanner_keeps_its_reason",
                False,
                "free_credits_used",
                True,
                False,
                200,
                False,
                "free_credits_used",
            ),
            (
                "free_only_cannot_turn_on_without_free_credits",
                False,
                "free_credits_used",
                True,
                True,
                400,
                False,
                "free_credits_used",
            ),
        ]
    )
    def test_disabled_reason_follows_the_enabled_toggle(
        self,
        _name: str,
        before: bool,
        reason_before: str | None,
        free_only: bool,
        after: bool,
        status: int,
        enabled_after: bool,
        reason_after: str | None,
    ) -> None:
        scanner = self._create_scanner(enabled=before, free_only=free_only)
        ReplayScanner.objects.filter(pk=scanner.pk).update(disabled_reason=reason_before)

        # One free credit is left, less than one observation costs, so the sweep would stop it straight away.
        with unsynced_allowance(free_credits=1):
            resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data={"enabled": after}, format="json")

        self.assertEqual(resp.status_code, status, resp.json())
        if status == 400:
            self.assertEqual(resp.json()["code"], "scanner_free_credits_used")
        scanner.refresh_from_db()
        self.assertEqual((scanner.enabled, scanner.disabled_reason), (enabled_after, reason_after))
        if status == 200:
            self.assertEqual(resp.json()["disabled_reason"], reason_after)

    @parameterized.expand(
        [
            ("rename", {"name": "renamed"}, ["replay_vision_scanner_edited"]),
            ("no_op", {}, []),
        ]
    )
    def test_full_body_save_reports_only_actually_changed_fields(
        self, _name: str, mutation: dict[str, Any], expected_events: list[str]
    ) -> None:
        # The UI PATCHes the entire form on save, so submitted-but-unchanged fields must not be
        # reported as edits and a save that changes nothing must not fire at all.
        scanner = self._create_scanner(enabled=True)
        body = {
            "name": scanner.name,
            "scanner_config": scanner.scanner_config,
            "model": scanner.model,
            "sampling_rate": scanner.sampling_rate,
            "enabled": scanner.enabled,
            **mutation,
        }
        with patch("products.replay_vision.backend.api.scanners.scanner_serializer.report_user_action") as report:
            resp = self.client.patch(f"{self.scanners_url}{scanner.id}/", data=body, format="json")

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([call.args[1] for call in report.call_args_list], expected_events)
        if expected_events:
            self.assertEqual(report.call_args.args[2]["edited_fields"], sorted(mutation.keys()))

    def test_a_flag_on_draft_returns_the_scope_it_watches(self) -> None:
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        drafted = ScannerDraft(
            name="checkout-friction",
            description="Sessions where checkout stalls",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "did the user get stuck?"},
            rationale="Checkout drop-off is the stated goal",
            query={"kind": "RecordingsQuery", "events": [{"id": "$pageview"}]},
            scope={"kind": "experiment", "experiment_id": 11, "variants": ["test"], "variants_source": "user"},
        )
        with (
            patch(
                "products.replay_vision.backend.api.scanners.viewset.draft_scanner_from_goal",
                return_value=drafted,
            ),
            patch("products.replay_vision.backend.api.scanners.viewset.report_user_action"),
        ):
            resp = self.client.post(
                f"{self.scanners_url}draft/",
                data={"goal": "find users who stall at checkout", "monthly_credit_budget": 5000},
                format="json",
            )

        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["scope"], drafted.scope)

    def test_a_chosen_experiment_the_api_cannot_store_is_refused(self) -> None:
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        with (
            patch(
                "products.replay_vision.backend.api.scanners.viewset.draft_scanner_from_goal",
                side_effect=UnrepresentableChosenScopeError(
                    "Checkout test", "one of its variant names starts or ends with a space"
                ),
            ),
            patch("products.replay_vision.backend.api.scanners.viewset.report_user_action"),
        ):
            resp = self.client.post(
                f"{self.scanners_url}draft/",
                data={"goal": "find users who stall at checkout", "monthly_credit_budget": 5000},
                format="json",
            )

        self.assertEqual(resp.status_code, 400, resp.json())
        # The cause has to reach the person: picking variants cannot fix a padded key.
        self.assertIn("starts or ends with a space", resp.json()["detail"])

    @parameterized.expand(
        [
            ("drafted", None, 200, True, None),
            ("model_failed", DraftError("model_call_failed"), 503, False, "model_call_failed"),
            ("bad_draft", DraftError("config_invalid", "tags are required"), 503, False, "config_invalid"),
        ]
    )
    def test_draft_reports_outcome(
        self,
        _name: str,
        error: Exception | None,
        expected_status: int,
        expected_success: bool,
        expected_reason: str | None,
    ) -> None:
        # A draft that reports nothing would read as user abandonment instead of a model failure.
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        drafted = ScannerDraft(
            name="stuck-in-onboarding",
            description="Sessions where onboarding stalls",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "did the user get stuck?"},
            rationale="Onboarding drop-off is the stated goal",
            query={"kind": "RecordingsQuery", "events": [{"id": "$pageview"}]},
        )
        goal = "find users who get stuck in onboarding"
        with (
            patch(
                "products.replay_vision.backend.api.scanners.viewset.draft_scanner_from_goal",
                side_effect=error,
                return_value=drafted,
            ),
            patch("products.replay_vision.backend.api.scanners.viewset.report_user_action") as report,
        ):
            resp = self.client.post(
                f"{self.scanners_url}draft/", data={"goal": goal, "monthly_credit_budget": 5000}, format="json"
            )

        self.assertEqual(resp.status_code, expected_status, resp.json())
        drafted_events = [call for call in report.call_args_list if call.args[1] == "replay_vision_scanner_drafted"]
        self.assertEqual(len(drafted_events), 1)
        properties = drafted_events[0].args[2]
        self.assertEqual(properties["success"], expected_success)
        self.assertEqual(properties["goal_length"], len(goal))
        # A uniform 503 can't be triaged, so the failure mode has to reach telemetry.
        self.assertEqual(properties.get("failure_reason"), expected_reason)
        # The goal is customer text; only its length may ride along.
        self.assertNotIn("goal", properties)


@patch("products.replay_vision.backend.scan_trigger.async_to_sync")
@patch("products.replay_vision.backend.scan_trigger.sync_connect")
class TestReplayVisionProductIntent(_VisionAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.scanner = self._create_scanner()
        get_client().delete(_team_key(self.team.id), _scanner_key(self.scanner.id))

    def observe_url(self, scanner_id: str) -> str:
        return f"{self.scanners_url}{scanner_id}/observe/"

    def bulk_url(self, scanner_id: str) -> str:
        return f"{self.scanners_url}{scanner_id}/bulk_observe/"

    def _intent(self) -> ProductIntent | None:
        return ProductIntent.objects.filter(team=self.team, product_type=ProductKey.REPLAY_VISION).first()

    def test_no_intent_before_anyone_touches_the_product(
        self, _mock_sync_connect: MagicMock, _mock_async_to_sync: MagicMock
    ) -> None:
        # Guards the baseline the other tests rest on: `_create_scanner` writes the row directly, so
        # only requests through the API register intent.
        self.assertIsNone(self._intent())

    def test_creating_a_scanner_registers_intent(
        self, _mock_sync_connect: MagicMock, _mock_async_to_sync: MagicMock
    ) -> None:
        resp = self.client.post(
            self.scanners_url,
            data={
                "name": "intent-create",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "did checkout complete?"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.json())

        intent = self._intent()
        assert intent is not None
        self.assertEqual(intent.contexts, {ProductIntentContext.REPLAY_VISION_SCANNER_CREATED: 1})

    def test_on_demand_scan_registers_intent(self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock) -> None:
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()

        resp = self.client.post(
            self.observe_url(str(self.scanner.id)), data={"session_id": "sess-intent"}, format="json"
        )
        self.assertEqual(resp.status_code, 202, resp.json())

        intent = self._intent()
        assert intent is not None
        self.assertEqual(intent.contexts, {ProductIntentContext.REPLAY_VISION_SCAN_TRIGGERED: 1})

    def test_bulk_scan_registers_intent_once_for_the_batch(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # The load-bearing assertion in this file: `register()` writes the intent row on every call,
        # and a bulk scan can carry hundreds of session ids. Registering per session would turn one
        # click into hundreds of writes on a request path that already fans out to Temporal.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()

        resp = self.client.post(
            self.bulk_url(str(self.scanner.id)),
            data={"session_ids": ["sess-a", "sess-b", "sess-c", "sess-d"]},
            format="json",
        )
        self.assertEqual(resp.status_code, 202, resp.json())

        intent = self._intent()
        assert intent is not None
        self.assertEqual(intent.contexts, {ProductIntentContext.REPLAY_VISION_SCAN_TRIGGERED: 1})

    def test_intent_records_the_calling_surface(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # `source` is what makes "do agent-triggered scans count toward activation" a filter rather
        # than a re-instrumentation, so it has to reach the emitted event.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()

        with patch("posthoganalytics.capture") as capture:
            resp = self.client.post(
                self.observe_url(str(self.scanner.id)),
                data={"session_id": "sess-source"},
                format="json",
                HTTP_X_POSTHOG_CLIENT="mcp",
            )
        self.assertEqual(resp.status_code, 202, resp.json())

        intent_events = [
            call for call in capture.call_args_list if call.kwargs.get("event") == "user showed product intent"
        ]
        self.assertEqual(len(intent_events), 1)
        properties = intent_events[0].kwargs["properties"]
        self.assertEqual(properties["product_key"], ProductKey.REPLAY_VISION)
        self.assertEqual(properties["intent_context"], ProductIntentContext.REPLAY_VISION_SCAN_TRIGGERED)
        self.assertEqual(properties["source"], "mcp")
        self.assertTrue(properties["is_first_intent_for_product"])

    def test_repeat_actions_accumulate_contexts_without_moving_the_clock(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # One row per (team, product), so `created_at` must stay put across later actions — it's the
        # funnel start date. The per-context counters are what activation criteria read.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()

        self.client.post(self.observe_url(str(self.scanner.id)), data={"session_id": "sess-1"}, format="json")
        first = self._intent()
        assert first is not None
        created_at = first.created_at

        self.client.post(self.observe_url(str(self.scanner.id)), data={"session_id": "sess-2"}, format="json")
        self.client.post(
            self.scanners_url,
            data={
                "name": "intent-second-action",
                "scanner_type": ScannerType.MONITOR,
                "scanner_config": {"prompt": "did checkout complete?"},
                "model": ScannerModel.GEMINI_3_8_FLASH,
            },
            format="json",
        )

        self.assertEqual(ProductIntent.objects.filter(team=self.team, product_type=ProductKey.REPLAY_VISION).count(), 1)
        intent = self._intent()
        assert intent is not None
        self.assertEqual(intent.created_at, created_at)
        self.assertEqual(
            intent.contexts,
            {
                ProductIntentContext.REPLAY_VISION_SCAN_TRIGGERED: 2,
                ProductIntentContext.REPLAY_VISION_SCANNER_CREATED: 1,
            },
        )

    def test_impersonated_session_does_not_register_intent(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # Staff impersonating a customer would otherwise start that team's activation clock.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()

        with patch("products.replay_vision.backend.api.scanners.lifecycle.is_impersonated_session", return_value=True):
            resp = self.client.post(
                self.observe_url(str(self.scanner.id)), data={"session_id": "sess-impersonated"}, format="json"
            )

        self.assertEqual(resp.status_code, 202, resp.json())
        self.assertIsNone(self._intent())

    def test_intent_failure_does_not_fail_the_request(
        self, mock_sync_connect: MagicMock, mock_async_to_sync: MagicMock
    ) -> None:
        # Intent is registered after the workflow has started; a 500 here would make the caller
        # retry a scan that already ran.
        mock_sync_connect.return_value = MagicMock()
        mock_async_to_sync.return_value = MagicMock()

        with patch.object(ProductIntent, "register", side_effect=Exception("intent backend down")):
            resp = self.client.post(
                self.observe_url(str(self.scanner.id)), data={"session_id": "sess-intent-down"}, format="json"
            )

        self.assertEqual(resp.status_code, 202, resp.json())
        self.assertIsNone(self._intent())
