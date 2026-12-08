import os
import time
from copy import deepcopy
from typing import Any

from unittest.mock import MagicMock, patch

from django.conf import settings
from django.test import SimpleTestCase, override_settings

import responses
import posthoganalytics
from parameterized import parameterized

from posthog.clickhouse.query_tagging import tags_context
from posthog.ph_client import (
    PH_US_API_KEY,
    PH_US_HOST,
    SYNC_SEND_MAX_RETRIES,
    SYNC_SEND_TIMEOUT_SECONDS,
    ScopedCapture,
    default_before_send,
    feature_enabled_or_false,
    get_client,
    get_feature_flag_or_none,
    ph_scoped_capture,
    redact_sensitive_url_segments,
    self_hosted_capture_reaches_posthog,
)
from posthog.tasks.ai_observability_usage_report import get_ph_client as get_ai_observability_usage_report_client


class TestFullAICaptureOptIn(SimpleTestCase):
    def test_get_client_opts_into_full_ai_capture(self):
        for region in ("US", "EU"):
            client = get_client(region, send=False, enable_local_evaluation=False)
            self.assertTrue(client.enable_full_ai_capture)

    def test_module_attribute_opts_default_client_into_full_ai_capture(self):
        self.assertTrue(posthoganalytics.enable_full_ai_capture)
        client = posthoganalytics.setup()
        self.assertTrue(client.enable_full_ai_capture)


class TestSyncSendAttempts(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "client_built_with_the_shared_setting",
                lambda: posthoganalytics.Posthog(
                    PH_US_API_KEY,
                    sync_mode=True,
                    max_retries=SYNC_SEND_MAX_RETRIES,
                    timeout=SYNC_SEND_TIMEOUT_SECONDS,
                ),
            ),
            ("ai_observability_usage_report_client", get_ai_observability_usage_report_client),
        ]
    )
    @responses.activate
    def test_a_failed_sync_send_is_retried_once_on_the_short_timeout(self, _name: str, build_client: Any) -> None:
        responses.post(f"{PH_US_HOST}/i/v1/analytics/events", status=503, json={"error": "unavailable"})

        with patch("posthoganalytics.capture_send.time.sleep"):
            event_uuid = build_client().capture("usage report sent", distinct_id="org-1")

        self.assertIsNone(event_uuid)
        self.assertEqual(
            [call.request.req_kwargs["timeout"] for call in responses.calls],
            [SYNC_SEND_TIMEOUT_SECONDS, SYNC_SEND_TIMEOUT_SECONDS],
        )


class TestPrivateScoutCapture(SimpleTestCase):
    @parameterized.expand([("default", None), ("US", "US"), ("EU", "EU")])
    def test_sql_query_filters_are_not_captured(self, _name: str, region: str | None) -> None:
        query: dict[str, Any] = {
            "kind": "DataVisualizationNode",
            "source": {
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE {filters}",
                "filters": {"properties": [{"key": "email", "value": ["private@example.com"]}]},
            },
        }
        original = deepcopy(query)
        client = (
            get_client(region, send=False, disabled=False, enable_local_evaluation=False)
            if region
            else posthoganalytics.Client(
                "test-key",
                send=False,
                enable_local_evaluation=False,
                before_send=default_before_send(private_scout_capture=False, self_hosted=False),
            )
        )
        assert client is not None
        messages = []
        before_send = client.before_send

        def record(message):
            result = before_send(message)
            if result is not None:
                messages.append(result)
            return result

        client.before_send = record
        try:
            for event, query_key, event_query in (
                ("query executed", "query", query),
                ("query execution failed", "query", query),
                ("query duplicate found", "query_json", query["source"]),
                ("$exception", "query", query),
                ("$exception", "query_json", query["source"]),
            ):
                captured = client.capture(event, distinct_id="synthetic", properties={query_key: event_query})
                if event == "$exception":
                    self.assertIsNone(captured)
                    continue
                assert captured is not None
                captured_query = messages[-1]["properties"][query_key]
                captured_source = captured_query.get("source", captured_query)
                self.assertNotIn("filters", captured_source)
                self.assertEqual(captured_source["query"], query["source"]["query"])
            self.assertEqual(query, original)
            with tags_context(query=query):
                self.assertIsNone(client.capture("$exception", distinct_id="synthetic"))
            with tags_context(query=None):
                self.assertIsNotNone(client.capture("$exception", distinct_id="synthetic"))
        finally:
            client.shutdown()

    def test_module_filter_matches_deployment_setting(self) -> None:
        with patch.multiple(
            posthoganalytics,
            default_client=None,
            disabled=False,
            send=False,
            enable_local_evaluation=False,
            enable_exception_autocapture=False,
        ):
            client = posthoganalytics.setup()
            assert client is not None
            try:
                self.assertIsNotNone(client.before_send)
                with tags_context(is_scout_experiment=True):
                    captured = client.capture(
                        "query executed", distinct_id="synthetic", properties={"is_scout_experiment": False}
                    )
                    self.assertEqual(captured is None, settings.SCOUT_LIVE_TRIALS_PRIVATE_CAPTURE)
                with tags_context(is_scout_experiment=False):
                    self.assertIsNotNone(
                        client.capture(
                            "query executed", distinct_id="synthetic", properties={"is_scout_experiment": True}
                        )
                    )
            finally:
                client.shutdown()

    @parameterized.expand([("US", False), ("EU", False), ("US", True), ("EU", True)])
    def test_regional_capture_respects_private_deployment_setting(self, region: str, private_capture: bool) -> None:
        before_send = MagicMock(side_effect=lambda message: message)
        with override_settings(SCOUT_LIVE_TRIALS_PRIVATE_CAPTURE=private_capture):
            client = get_client(
                region, disabled=False, send=False, enable_local_evaluation=False, before_send=before_send
            )
        assert client is not None
        try:
            with tags_context(is_scout_experiment=True):
                captured = client.capture("query executed", distinct_id="synthetic")
            self.assertEqual(captured is None, private_capture)
            self.assertEqual(before_send.call_count, 0 if private_capture else 1)
            with tags_context(is_scout_experiment=False):
                self.assertIsNotNone(client.capture("query executed", distinct_id="synthetic"))
            self.assertEqual(before_send.call_count, 1 if private_capture else 2)
            before_send.side_effect = lambda message: None
            with posthoganalytics.new_context(capture_exceptions=False):
                posthoganalytics.tag("$update_person_last_seen_at", False)
                self.assertIsNone(client.capture("query executed", distinct_id="synthetic"))
        finally:
            client.shutdown()

    @parameterized.expand(
        [
            ("cloud", False, False, {"$exception": True, "query executed": True}),
            ("cloud_private_scout", True, False, {"$exception": True, "query executed": True}),
            ("self_hosted", False, True, {"$exception": False, "query executed": True}),
            ("self_hosted_private_scout", True, True, {"$exception": False, "query executed": True}),
        ]
    )
    def test_default_before_send_drops_self_hosted_exceptions(
        self, _name: str, private_scout_capture: bool, self_hosted: bool, expected_kept: dict[str, bool]
    ) -> None:
        before_send = default_before_send(private_scout_capture=private_scout_capture, self_hosted=self_hosted)
        for event, kept in expected_kept.items():
            message = {"event": event, "distinct_id": "synthetic", "properties": {}}
            with tags_context(is_scout_experiment=False):
                result = message if before_send is None else before_send(message)
            self.assertEqual(result is not None, kept, event)
            if kept:
                self.assertEqual(result, message)
                with posthoganalytics.new_context(capture_exceptions=False):
                    posthoganalytics.tag("$update_person_last_seen_at", False)
                    result = before_send({"event": event, "properties": {"retained": True}})
                self.assertEqual(
                    result,
                    {"event": event, "properties": {"retained": True, "$update_person_last_seen_at": False}},
                )
                properties = {"$update_person_last_seen_at": False} if event == "$exception" else {}
                self.assertEqual(
                    before_send({"event": event, "properties": {}}), {"event": event, "properties": properties}
                )
        if private_scout_capture and before_send is not None:
            with tags_context(is_scout_experiment=True):
                self.assertIsNone(before_send({"event": "query executed", "distinct_id": "synthetic"}))

    @parameterized.expand(
        [
            ("self_hosted", True, False, True),
            ("self_hosted_self_capture", True, True, False),
            ("cloud_or_local", False, False, False),
        ]
    )
    def test_self_hosted_capture_reaches_posthog(
        self, _name: str, hobby: bool, self_capture: bool, expected: bool
    ) -> None:
        with (
            patch("posthog.ph_client.is_hobby", return_value=hobby),
            override_settings(TEST=False, SELF_CAPTURE=self_capture),
        ):
            self.assertEqual(self_hosted_capture_reaches_posthog(), expected)

    @parameterized.expand([("false", False), ("true", True), ("unset", None), ("zero", 0)])
    @override_settings(SCOUT_LIVE_TRIALS_PRIVATE_CAPTURE=False)
    @patch("posthoganalytics.client.flags")
    def test_minimal_flag_events_preserve_only_explicit_last_seen_suppression(
        self, _name: str, control: bool | int | None, mock_flags: MagicMock
    ) -> None:
        mock_flags.return_value = {
            "flags": {
                "report-routing": {"key": "report-routing", "value": True, "metadata": {"has_experiment": False}}
            },
            "minimalFlagCalledEvents": True,
        }
        before_send = MagicMock(side_effect=lambda message: message)
        client = get_client(send=False, disabled=False, enable_local_evaluation=False, before_send=before_send)
        assert client is not None
        try:
            with posthoganalytics.new_context(capture_exceptions=False):
                if control is not None:
                    posthoganalytics.tag("$update_person_last_seen_at", control)
                posthoganalytics.tag("unrelated_tag", "excluded")
                self.assertIs(client.get_feature_flag("report-routing", "recipient"), True)
            before_send.assert_called_once()
            message = before_send.call_args.args[0]
            self.assertEqual(message["event"], "$feature_flag_called")
            self.assertEqual(message["distinct_id"], "recipient")
            self.assertEqual(message["properties"]["$feature_flag"], "report-routing")
            self.assertNotIn("unrelated_tag", message["properties"])
            self.assertEqual("$update_person_last_seen_at" in message["properties"], control is False)
            if control is False:
                self.assertIs(message["properties"]["$update_person_last_seen_at"], False)

            self.assertIs(client.get_feature_flag("report-routing", "interactive-user"), True)
            self.assertEqual(before_send.call_count, 2)
            self.assertNotIn("$update_person_last_seen_at", before_send.call_args.args[0]["properties"])
        finally:
            client.shutdown()


class TestSecondaryTelemetryLastSeen(SimpleTestCase):
    @parameterized.expand([("module",), ("regional",), ("regional_custom_callback",)])
    @override_settings(SCOUT_LIVE_TRIALS_PRIVATE_CAPTURE=False)
    def test_technical_events_do_not_count_as_user_activity(self, client_kind: str) -> None:
        with patch.multiple(
            posthoganalytics,
            default_client=None,
            disabled=False,
            send=False,
            enable_local_evaluation=False,
            enable_exception_autocapture=False,
        ):
            if client_kind == "module":
                client = posthoganalytics.setup()
            else:
                custom_callback = (
                    (lambda message: {**message, "properties": {"callback_property": True}})
                    if client_kind == "regional_custom_callback"
                    else None
                )
                client = get_client(
                    send=False, disabled=False, enable_local_evaluation=False, before_send=custom_callback
                )
            assert client is not None
            original_before_send = client.before_send
            assert original_before_send is not None
            captured_messages: list[dict[str, Any]] = []

            def observe_capture(message: dict[str, Any]) -> dict[str, Any] | None:
                result = original_before_send(message)
                if result is not None:
                    captured_messages.append(result)
                return result

            client.before_send = observe_capture
            try:
                for event, suppressed in (
                    ("$ai_generation", True),
                    ("$ai_span", True),
                    ("$ai_trace", True),
                    ("$exception", True),
                    ("conversation message sent", False),
                    ("ai prompt submitted", False),
                    ("$pageview", False),
                ):
                    with self.subTest(event=event):
                        self.assertIsNotNone(client.capture(event, distinct_id="interactive-user"))
                        message = captured_messages[-1]
                        self.assertEqual(message["event"], event)
                        self.assertEqual(message["distinct_id"], "interactive-user")
                        self.assertEqual("$update_person_last_seen_at" in message["properties"], suppressed)
                        if suppressed:
                            self.assertIs(message["properties"]["$update_person_last_seen_at"], False)
                        if client_kind == "regional_custom_callback":
                            self.assertIs(message["properties"]["callback_property"], True)
            finally:
                client.shutdown()


class TestScopedCaptureFlush(SimpleTestCase):
    def test_flush_waits_indefinitely_rather_than_taking_the_default_budget(self):
        # The SDK's default is a 10 second budget, and on expiry it logs and returns with items still
        # queued — indistinguishable from a drained buffer. Callers flush before writing a durable
        # "events delivered" checkpoint, so an early return there loses exactly the events the flush
        # exists to protect. Nothing else surfaces the difference, so pin the argument.
        client = MagicMock()
        ScopedCapture(client).flush()
        client.flush.assert_called_once_with(timeout_seconds=None)

    @override_settings(CLOUD_DEPLOYMENT="EU")
    @patch("posthog.ph_client.get_client")
    def test_scoped_capture_uses_requested_region(self, get_client_mock: MagicMock) -> None:
        client = MagicMock()
        get_client_mock.return_value = client

        with ph_scoped_capture(region="EU") as capture:
            capture(distinct_id="person", event="event")

        get_client_mock.assert_called_once_with("EU")
        client.capture.assert_called_once_with(distinct_id="person", event="event")
        client.shutdown.assert_called_once()

    @override_settings(CLOUD_DEPLOYMENT="EU")
    def test_cross_region_capture_preserves_the_event_region(self) -> None:
        before_send = MagicMock(side_effect=lambda event: event)
        client = get_client("US", send=False, disabled=False, enable_local_evaluation=False, before_send=before_send)
        with patch("posthog.ph_client.get_client", return_value=client) as make_client:
            with ph_scoped_capture(region="US", event_region="EU") as capture:
                capture(distinct_id="person", event="account_audit_finished")
        make_client.assert_called_once_with("US")
        self.assertEqual(before_send.call_args.args[0]["properties"]["region"], "EU")


class TestGetClientTestGuard(SimpleTestCase):
    def test_client_is_disabled_under_test_settings(self) -> None:
        # apps.py disables the module-level client under TEST, but a client built here
        # is a fresh instance that never sees that flag. Without its own guard, any
        # test running in cloud mode captures to the real project.
        client = get_client()
        assert client is not None
        self.assertTrue(client.disabled)

    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_client_stays_disabled_when_a_test_runs_in_cloud_mode(self) -> None:
        # is_cloud() is the only other guard on this path, so a test that overrides
        # CLOUD_DEPLOYMENT to exercise cloud behaviour would otherwise emit for real.
        client = get_client()
        assert client is not None
        self.assertTrue(client.disabled)

    def test_explicit_disabled_wins(self) -> None:
        client = get_client(disabled=False)
        assert client is not None
        self.assertFalse(client.disabled)

    @parameterized.expand(
        [
            # Hobby passes the literal string "false" by default, which is truthy as a raw env value.
            ("env_false_string_keeps_capture_on", "false", False, False),
            ("opted_out", "true", True, True),
        ]
    )
    def test_default_follows_parsed_opt_out_setting(
        self, _name: str, env_value: str, opt_out: bool, expected_disabled: bool
    ) -> None:
        with (
            patch.dict(os.environ, {"OPT_OUT_CAPTURE": env_value}),
            override_settings(TEST=False, OPT_OUT_CAPTURE=opt_out),
        ):
            client = get_client(send=False, enable_local_evaluation=False)
        assert client is not None
        self.assertEqual(client.disabled, expected_disabled)

    def test_unknown_region_returns_nothing(self) -> None:
        self.assertIsNone(get_client(region="MARS"))


class TestPersistedFeatureFlags(SimpleTestCase):
    @parameterized.expand(
        [
            (f"{helper.__name__}_{name}", helper, cloud_deployment, persisted, expected)
            for helper in (feature_enabled_or_false, get_feature_flag_or_none)
            for name, cloud_deployment, persisted, expected in [
                ("persisted_on_self_hosted", None, ["today-rail-nav"], True),
                ("persisted_on_cloud", "US", ["today-rail-nav"], False),
                ("not_persisted_on_self_hosted", None, ["other-flag"], False),
            ]
        ]
    )
    def test_persisted_flags_are_on_only_for_self_hosted(
        self, _name: str, helper: Any, cloud_deployment: str | None, persisted: list[str], expected: bool
    ) -> None:
        with (
            override_settings(CLOUD_DEPLOYMENT=cloud_deployment, PERSISTED_FEATURE_FLAGS=persisted),
            patch("posthoganalytics.feature_enabled", return_value=False),
            patch("posthoganalytics.get_feature_flag", return_value=False),
        ):
            self.assertEqual(helper("today-rail-nav", "user-1"), expected)


USER_UUID = "0190f1a2-3b4c-7d5e-8f60-718293a4b5c6"
INVITE_ID = "0190f1a2-9c8b-7a69-8584-736251403f2e"
RESET_TOKEN = "cxmplq-0123456789abcdef0123456789abcdef"


class TestSensitiveUrlRedaction(SimpleTestCase):
    @parameterized.expand([("cloud", False), ("self_hosted", True)])
    def test_default_before_send_redacts_sensitive_url_segments(self, _name: str, self_hosted: bool) -> None:
        before_send = default_before_send(private_scout_capture=False, self_hosted=self_hosted)
        message = {
            "event": "user signed up",
            "distinct_id": "synthetic",
            "properties": {
                "$current_url": f"https://us.posthog.com/api/signup/{INVITE_ID}/",
                "$request_path": f"/api/signup/{INVITE_ID}/",
                "http_referer": f"https://us.posthog.com/reset/{USER_UUID}/{RESET_TOKEN}",
                "nested": {"urls": [f"/api/reset_2fa/{USER_UUID}/?token={RESET_TOKEN}"]},
                "social_login": f"/login/google-oauth2/?invite_id={INVITE_ID}",
                "long_query": f"/api/reset/{USER_UUID}/?x={'a' * 300}&token={RESET_TOKEN}",
                "agentic_login": f"https://us.posthog.com/agentic/login?token={RESET_TOKEN}&team_id=2",
                "stripe_login": f"/api/partners/stripe/login?team_id=2&token={RESET_TOKEN}",
                "encoded_login": f"/agentic/login?to%6Ben={RESET_TOKEN}%2Dx#{RESET_TOKEN}",
                "quoted_login": f"/agentic/login?utm=it's&token={RESET_TOKEN}",
                "slashed_login": f"/api/partners//stripe//login//?token={RESET_TOKEN}",
                "kept": 1,
            },
        }

        result = before_send(message)

        assert result is not None
        self.assertEqual(
            result["properties"],
            {
                "$current_url": "https://us.posthog.com/api/signup/:id/",
                "$request_path": "/api/signup/:id/",
                "http_referer": f"https://us.posthog.com/reset/{USER_UUID}/:token",
                "nested": {"urls": [f"/api/reset_2fa/{USER_UUID}/?token=:token"]},
                "social_login": "/login/google-oauth2/?invite_id=:id",
                "long_query": f"/api/reset/{USER_UUID}/?x={'a' * 300}&token=:token",
                "agentic_login": "https://us.posthog.com/agentic/login?:query",
                "stripe_login": "/api/partners/stripe/login?:query",
                "encoded_login": "/agentic/login?:query",
                "quoted_login": "/agentic/login?:query",
                "slashed_login": "/api/partners//stripe//login//?:query",
                "kept": 1,
            },
        )

    def test_default_before_send_keeps_other_urls(self) -> None:
        before_send = default_before_send(private_scout_capture=False, self_hosted=False)
        properties = {
            "$current_url": "https://us.posthog.com/api/signup/precheck",
            "$request_path": f"/verify_email/{USER_UUID}",
        }

        result = before_send({"event": "query executed", "properties": dict(properties)})

        assert result is not None
        self.assertEqual(result["properties"], properties)

    def test_message_without_sensitive_urls_is_not_copied(self) -> None:
        message = {
            "event": "query executed",
            "properties": {"$current_url": "https://us.posthog.com/project/1", "nested": {"urls": ["/signup"]}},
        }

        self.assertIs(redact_sensitive_url_segments(message), message)

    def test_long_text_without_a_token_is_scanned_in_linear_time(self) -> None:
        text = f"/reset/{USER_UUID}/?next=" * 20_000
        message = {"event": "$exception", "properties": {"token": text}}

        start = time.monotonic()
        result = redact_sensitive_url_segments(message)

        self.assertLess(time.monotonic() - start, 2)
        self.assertIs(result, message)

    def test_request_context_is_redacted(self) -> None:
        client = posthoganalytics.Client(
            "test-key",
            send=False,
            enable_local_evaluation=False,
            before_send=default_before_send(private_scout_capture=False, self_hosted=False),
        )
        messages = []
        before_send = client.before_send

        def record(message):
            result = before_send(message)
            if result is not None:
                messages.append(result)
            return result

        client.before_send = record
        try:
            with posthoganalytics.new_context(capture_exceptions=False):
                posthoganalytics.tag("$current_url", f"https://us.posthog.com/api/signup/{INVITE_ID}/")
                client.capture("user joined organization", distinct_id="synthetic")
        finally:
            client.shutdown()

        self.assertEqual(messages[0]["properties"]["$current_url"], "https://us.posthog.com/api/signup/:id/")

    @override_settings(CLOUD_DEPLOYMENT="US", SCOUT_LIVE_TRIALS_PRIVATE_CAPTURE=False)
    def test_scoped_capture_is_redacted(self) -> None:
        client = get_client("US", send=False, disabled=False, enable_local_evaluation=False)
        assert client is not None
        capture_filter = client.before_send
        messages: list[dict[str, Any]] = []

        def record(message: dict[str, Any]) -> dict[str, Any] | None:
            result = capture_filter(message)
            if result is not None:
                messages.append(result)
            return result

        client.before_send = record
        with patch("posthog.ph_client.get_client", return_value=client):
            with ph_scoped_capture() as capture:
                capture(
                    distinct_id="synthetic",
                    event="heatmap prewarm wasted",
                    properties={"url": f"https://us.posthog.com/reset/{USER_UUID}/{RESET_TOKEN}"},
                )

        self.assertEqual(messages[0]["properties"]["url"], f"https://us.posthog.com/reset/{USER_UUID}/:token")
