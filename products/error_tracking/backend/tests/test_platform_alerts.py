import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from posthog.test.base import APIBaseTest
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from parameterized import parameterized
from pydantic import ValidationError
from rest_framework import status

from posthog.slack.channels import clip_text
from posthog.slack.formatting import escape_slack_mrkdwn

from products.alerts_platform.backend.facade.contracts import (
    AlertEventKind,
    AnnouncedTransition,
    MessageLink,
    SlackMemberLookup,
    SlackMessageContent,
)
from products.error_tracking.backend.platform_alerts.registration import render_slack_message
from products.error_tracking.backend.platform_alerts.source_config import (
    MAX_ALERT_PROPERTY_FILTERS,
    MAX_ALERT_SOURCE_CONFIG_BYTES,
    ErrorTrackingPlatformAlertConfig,
)
from products.error_tracking.backend.platform_alerts.wording import alert_url, describe_transition

_NEW_ISSUES = {"triggers": ["issue_created"]}
_ISSUE_GROUPING = {"mode": "by_result_labels", "keys": ["issue_id"]}
_EXAMPLE_PROJECT = MessageLink(label="Example app", url="http://localhost:8010/project/1")


class TestErrorTrackingAlertConfig(SimpleTestCase):
    @parameterized.expand(
        [
            ("filter_count", MAX_ALERT_PROPERTY_FILTERS + 1, "production"),
            ("config_bytes", 1, "a" * MAX_ALERT_SOURCE_CONFIG_BYTES),
            ("config_utf8_bytes", 1, "😀" * (MAX_ALERT_SOURCE_CONFIG_BYTES // 4)),
        ]
    )
    def test_oversized_filters_are_refused(self, _name: str, count: int, value: str) -> None:
        config = {
            "condition": _NEW_ISSUES,
            "filters": {
                "properties": [
                    {"key": "environment", "type": "event", "operator": "exact", "value": value} for _ in range(count)
                ]
            },
        }
        with self.assertRaises(ValidationError):
            ErrorTrackingPlatformAlertConfig.model_validate(config)

    def test_filter_count_limit_is_inclusive(self) -> None:
        properties = [
            {"key": f"property_{i}", "type": "event", "operator": "exact", "value": "production"}
            for i in range(MAX_ALERT_PROPERTY_FILTERS)
        ]
        config = ErrorTrackingPlatformAlertConfig.model_validate(
            {"condition": _NEW_ISSUES, "filters": {"properties": properties}}
        )
        assert config.filters.properties == properties

    def test_config_size_limit_is_inclusive(self) -> None:
        properties = [{"key": "service", "type": "event", "operator": "exact", "value": ""}]
        config = {"condition": _NEW_ISSUES, "filters": {"properties": properties}}
        overhead = len(json.dumps(config, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        properties[0]["value"] = "a" * (MAX_ALERT_SOURCE_CONFIG_BYTES - overhead)
        parsed = ErrorTrackingPlatformAlertConfig.model_validate(config)
        assert parsed.filters.properties == properties

        properties[0]["value"] += "a"
        with self.assertRaises(ValidationError):
            ErrorTrackingPlatformAlertConfig.model_validate(config)

    @parameterized.expand(
        [
            ("no_trigger", {"triggers": []}),
            ("unknown_trigger", {"triggers": ["issue_spiking"]}),
            ("unknown_key", {"triggers": ["issue_created"], "throttle_seconds": 60}),
        ]
    )
    def test_a_condition_that_cannot_be_evaluated_is_refused(self, _name: str, condition: dict[str, Any]) -> None:
        with self.assertRaises(ValidationError):
            ErrorTrackingPlatformAlertConfig.model_validate({"condition": condition})


class TestErrorTrackingAlertCreate(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("posthoganalytics.feature_enabled", return_value=True))

    def _create(self, source_config: dict[str, Any], grouping: dict[str, Any] | None = _ISSUE_GROUPING) -> Any:
        body: dict[str, Any] = {
            "source_kind": "error_tracking",
            "name": "New checkout errors",
            "enabled": True,
            "source_config": source_config,
        }
        if grouping is not None:
            body["grouping"] = grouping
        return self.client.post(f"/api/projects/{self.team.id}/platform_alerts/", body, format="json")

    def test_an_error_tracking_alert_is_created_through_the_platform_api(self) -> None:
        response = self._create(
            {
                "condition": {"triggers": ["issue_created", "issue_reopened"]},
                "filters": {
                    "properties": [
                        {"key": "$exception_types", "value": ["TypeError"], "operator": "exact", "type": "event"}
                    ]
                },
            }
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["source_kind"] == "error_tracking"
        assert response.json()["check_interval_minutes"] == 1

    @parameterized.expand(
        [
            ("single_instance", None),
            ("another_label", {"mode": "by_result_labels", "keys": ["issue_name"]}),
        ]
    )
    def test_an_alert_not_grouped_by_issue_is_refused(self, _name: str, grouping: dict[str, Any] | None) -> None:
        response = self._create({"condition": _NEW_ISSUES}, grouping=grouping)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "grouping"

    @parameterized.expand(
        [
            ("not_an_event_property", {"key": "not_a_function(1)", "type": "hogql"}),
            # It would compile to a constant true, so the alert would match every issue.
            ("without_a_value", {"key": "environment", "type": "event", "operator": "exact"}),
            # A change's snapshot has no description, so the filter would read it as unset.
            ("key_not_a_string", {"key": [], "type": "event", "operator": "exact", "value": "x"}),
            ("not_in_the_snapshot", {"key": "description", "type": "event", "operator": "icontains", "value": "x"}),
        ]
    )
    def test_filters_that_cannot_run_are_refused(self, _name: str, property_filter: dict[str, Any]) -> None:
        response = self._create({"condition": _NEW_ISSUES, "filters": {"properties": [property_filter]}})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "source_config"

    def test_an_incident_destination_is_refused(self) -> None:
        created = self._create({"condition": _NEW_ISSUES})
        assert created.status_code == status.HTTP_201_CREATED, created.json()

        response = self.client.post(
            f"/api/projects/{self.team.id}/platform_alerts/{created.json()['id']}/destinations/",
            {"type": "pagerduty", "pagerduty_routing_key": "0123456789abcdef0123456789abcdef"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "type"

    def test_the_error_tracking_flag_alone_allows_configuration_and_destinations(self) -> None:
        self.enterContext(
            patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda key, *_args, **_kwargs: key == "platform-alerts-source-error-tracking",
            )
        )

        created = self._create({"condition": _NEW_ISSUES})
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        alert_id = created.json()["id"]
        listed = self.client.get(f"/api/projects/{self.team.id}/platform_alerts/?source_kind=error_tracking")
        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert [alert["id"] for alert in listed.json()["results"]] == [alert_id]
        destination = self.client.post(
            f"/api/projects/{self.team.id}/platform_alerts/{alert_id}/destinations/",
            {"type": "webhook", "webhook_url": "https://example.com/hooks/alerts"},
            format="json",
        )
        assert destination.status_code == status.HTTP_201_CREATED, destination.json()

    def test_a_project_without_the_rollout_flag_cannot_create_one(self) -> None:
        self.enterContext(
            patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda key, *_args, **_kwargs: key != "platform-alerts-source-error-tracking",
            )
        )

        response = self._create({"condition": _NEW_ISSUES})

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert response.json()["code"] == "feature_flag_required"


class TestErrorTrackingAlertWording(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "by_fingerprint",
                {"fingerprint": "abc/def"},
                "http://localhost:8010/project/1/error-tracking/fingerprint/abc%2Fdef",
            ),
            ("by_issue_without_fingerprint", {}, "http://localhost:8010/project/1/error-tracking/issue-1"),
            (
                "by_issue_with_empty_fingerprint",
                {"fingerprint": ""},
                "http://localhost:8010/project/1/error-tracking/issue-1",
            ),
        ]
    )
    def test_a_message_names_the_issue_and_links_to_it(
        self, _name: str, source_detail: dict[str, Any], expected_url: str
    ) -> None:
        transition = AnnouncedTransition(
            grouping_key="issue-1",
            kind=AlertEventKind.FIRING,
            episode_started_at=datetime(2026, 11, 17, tzinfo=UTC),
            value=None,
            labels={"issue_id": "issue-1", "issue_name": "TypeError: x is undefined", "trigger": "issue_reopened"},
            condition={"triggers": ["issue_reopened"]},
            source_config={"condition": {"triggers": ["issue_reopened"]}},
            error_message=None,
            occurred_at=datetime(2026, 11, 17, tzinfo=UTC),
            source_detail=source_detail,
        )

        description = describe_transition(project_id=1, transition=transition)

        assert {detail.label: detail.value for detail in description.details} == {
            "Issue": "TypeError: x is undefined",
            "Change": "Reopened",
        }
        assert description.data_link is not None
        assert description.data_link.url == expected_url

        content = render_slack_message(
            team_id=1,
            transition=transition,
            alert_name="Production errors",
            alert_url=alert_url(1, UUID(int=1)),
            project=None,
            image=None,
        )
        assert content is not None
        assert content.blocks[0]["text"]["text"] == f"*<{expected_url}|TypeError: x is undefined>*"


class TestErrorTrackingAlertSlack(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.transition = AnnouncedTransition(
            grouping_key="issue-1",
            kind=AlertEventKind.FIRING,
            episode_started_at=datetime(2026, 11, 17, tzinfo=UTC),
            value=None,
            labels={"issue_id": "issue-1", "issue_name": "TypeError", "trigger": "issue_created"},
            condition={"triggers": ["issue_created"]},
            source_config={"condition": {"triggers": ["issue_created"]}},
            error_message=None,
            occurred_at=datetime(2026, 11, 17, tzinfo=UTC),
            source_detail={"status": "active", "issue_description": "Cannot read properties of undefined"},
        )

    def _render(
        self,
        *,
        transition: AnnouncedTransition | None = None,
        alert_name: str = "Production errors",
        project: MessageLink | None = _EXAMPLE_PROJECT,
        lookup_slack_member: SlackMemberLookup | None = None,
    ) -> SlackMessageContent | None:
        return render_slack_message(
            team_id=1,
            transition=transition or self.transition,
            alert_name=alert_name,
            alert_url=alert_url(1, UUID(int=1)),
            project=project,
            image=None,
            lookup_slack_member=lookup_slack_member,
        )

    @parameterized.expand(
        [
            ("issue_created", AlertEventKind.FIRING, "Issue created"),
            ("issue_reopened", AlertEventKind.APPEARED, "Issue reopened"),
            ("issue_assigned", AlertEventKind.FIRING, "Issue assigned"),
        ]
    )
    def test_issue_notification_names_the_change_and_links_to_the_issue(
        self, trigger: str, kind: AlertEventKind, summary: str
    ) -> None:
        transition = replace(self.transition, kind=kind, labels={**self.transition.labels, "trigger": trigger})

        content = self._render(transition=transition)

        assert content is not None
        assert not content.attachments
        assert content.include_platform_context is False
        title, body, metadata, footer = content.blocks
        assert [block["type"] for block in content.blocks] == ["section", "section", "context", "context"]
        assert title["text"]["text"] == "🔴 *<http://localhost:8010/project/1/error-tracking/issue-1|TypeError>*"
        assert title["text"]["verbatim"] is True
        assert body["text"] == {"type": "plain_text", "text": "Cannot read properties of undefined"}
        assert metadata["elements"][0]["text"] == "Active"
        assert footer["elements"][0]["text"] == f"{summary} · <{alert_url(1, UUID(int=1))}|Alert settings>"
        for value in (summary, transition.labels["issue_name"], "Production errors", "Example app"):
            assert value in content.text

    @parameterized.expand(
        [
            ("assigned", {"assignee_name": "Casey Example"}, "Assigned to Casey Example"),
            (
                "reassigned",
                {"assignee_name": "Casey Example", "previous_assignee_name": "Avery Example"},
                "Reassigned from Avery Example to Casey Example",
            ),
            (
                "unknown_previous",
                {"assignee_name": "Casey Example", "previous_assignee_name": 7},
                "Assigned to Casey Example",
            ),
            (
                "unknown_current",
                {"assignee_name": 7, "previous_assignee_name": "Avery Example"},
                "Issue assigned",
            ),
        ]
    )
    def test_assignment_message_names_the_recorded_transition(
        self, _name: str, detail: dict[str, Any], expected: str
    ) -> None:
        transition = replace(
            self.transition,
            labels={**self.transition.labels, "trigger": "issue_assigned"},
            source_detail=detail,
        )

        content = self._render(transition=transition)

        assert content is not None
        assert content.blocks[-1]["elements"][0]["text"] == f"{expected} · <{alert_url(1, UUID(int=1))}|Alert settings>"
        assert expected in content.text

    @parameterized.expand(
        [
            ("assignment", "issue_assigned", "123", "U12345", "<@U12345>", True),
            ("unmapped", "issue_assigned", "123", None, "Casey Example", True),
            ("invalid_member_id", "issue_assigned", "123", "U12345><!channel", "Casey Example", True),
            ("role", "issue_assigned", None, "U12345", "Casey Example", False),
            ("creation", "issue_created", "123", "U12345", "Casey Example", False),
            ("reopen", "issue_reopened", "123", "U12345", "Casey Example", False),
        ]
    )
    def test_only_assignment_alerts_mention_a_resolved_slack_member(
        self, _name: str, trigger: str, user_id: str | None, slack_id: str | None, expected: str, lookup: bool
    ) -> None:
        transition = replace(
            self.transition,
            labels={**self.transition.labels, "trigger": trigger},
            source_detail={"assignee_name": "Casey Example", "assignee_user_id": user_id},
        )
        lookup_member = Mock(return_value=slack_id)

        content = self._render(transition=transition, lookup_slack_member=lookup_member)

        assert content is not None
        assert content.blocks[-2]["elements"][0]["text"] == expected
        assert "<@" not in content.text
        assert "<@" not in content.blocks[-1]["elements"][0]["text"]
        if lookup:
            lookup_member.assert_called_once_with(123)
        else:
            lookup_member.assert_not_called()

    @parameterized.expand(
        [
            ("errored", AlertEventKind.ERRORED, "issue_created"),
            ("broken", AlertEventKind.BROKEN, "issue_created"),
            ("resolved", AlertEventKind.RESOLVED, "issue_created"),
            ("delivery_test", AlertEventKind.FIRING, ""),
            ("unknown_trigger", AlertEventKind.FIRING, "future_trigger"),
        ]
    )
    def test_non_issue_notifications_keep_the_platform_layout(
        self, _name: str, kind: AlertEventKind, trigger: str
    ) -> None:
        transition = replace(self.transition, kind=kind, labels={**self.transition.labels, "trigger": trigger})

        assert self._render(transition=transition) is None

    @parameterized.expand(
        [
            (
                "mentions",
                "<!channel> <https://example.com/hidden|safe> & @here",
                "&lt;!channel&gt; &lt;https://example.com/hidden|safe&gt; &amp; @here",
            ),
            ("bare_urls", "https://example.com/path www.example.com", "https://example.com/path www.example.com"),
            ("long_escaped_names", "&<" * 2000, "&amp;&lt;" * 20),
            ("long_unicode_names", "😀" * 500, "😀" * 40),
        ]
    )
    def test_untrusted_names_stay_literal_and_fit_slack_blocks(
        self, _name: str, value: str, escaped_prefix: str
    ) -> None:
        transition = replace(
            self.transition,
            labels={**self.transition.labels, "issue_name": value, "trigger": "issue_assigned"},
            source_detail={"severity": "high", "assignee_name": value, "previous_assignee_name": value},
        )

        content = self._render(
            transition=transition,
            alert_name=value,
            project=MessageLink(label=value, url="http://localhost:8010/project/1"),
        )

        assert content is not None
        assert content.parse == "none"
        header, metadata, footer = content.blocks
        assert header["text"]["type"] == "mrkdwn"
        assert header["text"]["text"] == (
            f"*<http://localhost:8010/project/1/error-tracking/issue-1|{escape_slack_mrkdwn(clip_text(value, 150))}>*"
        )
        for text in [header["text"], *metadata["elements"], *footer["elements"]]:
            assert text["verbatim"] is True
            assert len(text["text"]) <= 3000
            assert "<!channel>" not in text["text"]
            assert "<https://example.com/hidden|safe>" not in text["text"]
        assert escaped_prefix in metadata["elements"][0]["text"]
        assert "<!channel>" not in content.text
        assert "<https://example.com/hidden|safe>" not in content.text
        if len(value) > 150:
            assert "…" in header["text"]["text"]

    @parameterized.expand(
        [
            ("low", {"severity": "low"}, "Severity: Low"),
            ("medium", {"severity": "medium"}, "Severity: Medium"),
            ("status", {"status": "active"}, "Status: Active"),
            ("unknown_status", {"status": "future", "severity": "low"}, "Severity: Low"),
            (
                "high_user",
                {"status": "active", "severity": "high", "assignee_name": "Casey Example"},
                "Status: Active · Severity: High · Assignee: Casey Example",
            ),
            (
                "critical_role",
                {"severity": "critical", "assignee_name": "Backend"},
                "Severity: Critical · Assignee: Backend",
            ),
            ("assignee_only", {"assignee_name": "Backend"}, "Assignee: Backend"),
            ("unknown_severity", {"severity": "urgent", "assignee_name": "Backend"}, "Assignee: Backend"),
            ("absent", {}, None),
            ("empty", {"severity": None, "assignee_name": " \n "}, None),
            ("invalid", {"severity": 7, "assignee_name": []}, None),
        ]
    )
    def test_optional_severity_and_assignee_metadata(
        self, _name: str, source_detail: dict[str, Any], expected: str | None
    ) -> None:
        content = self._render(transition=replace(self.transition, source_detail=source_detail))

        assert content is not None
        metadata_rows = [block for block in content.blocks[:-1] if block["type"] == "context"]
        if expected is not None:
            [metadata] = metadata_rows
            values = dict(detail.split(": ", 1) for detail in expected.split(" · "))
            severity = f"*{values['Severity']} severity*" if "Severity" in values else None
            assert metadata["elements"][0]["text"] == " · ".join(
                value for value in (severity, values.get("Status"), values.get("Assignee")) if value
            )
            for detail in expected.split(" · "):
                assert detail in content.text
        else:
            assert metadata_rows == []
            assert "Severity:" not in content.text
            assert "Assignee:" not in content.text

    @parameterized.expand([("missing", None), ("empty", ""), ("blank", " \n ")])
    def test_missing_issue_metadata_links_to_the_issue_list(self, _name: str, issue_name: str | None) -> None:
        labels = {"trigger": "issue_created"}
        if issue_name is not None:
            labels["issue_name"] = issue_name
        transition = replace(self.transition, grouping_key="", labels=labels)

        content = self._render(transition=transition, project=None)

        assert content is not None
        header, _, metadata, footer = content.blocks
        assert header["text"]["text"] == "🔴 *<http://localhost:8010/project/1/error-tracking|Unnamed issue>*"
        assert metadata["elements"][0]["text"] == "Active"
        assert footer["elements"][0]["text"] == f"Issue created · <{alert_url(1, UUID(int=1))}|Alert settings>"
