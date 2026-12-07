from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, time, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import patch

from django.db import OperationalError, connection
from django.test import SimpleTestCase, override_settings

from clickhouse_driver.errors import ServerException
from parameterized import parameterized
from rest_framework import status
from rest_framework.test import APIClient

from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.execute import sync_execute
from posthog.clickhouse.client.limit import DEFAULT_APP_ORG_CONCURRENT_QUERIES, app_org_concurrency_slot
from posthog.constants import AvailableFeature
from posthog.errors import wrap_clickhouse_query_error
from posthog.kafka_client.client import KafkaProducerForTests
from posthog.kafka_client.topics import KAFKA_EMAIL_STATUS
from posthog.models import Element, Organization, OrganizationMembership, ProjectSecretAPIKey, Team
from posthog.models.instance_setting import override_instance_config
from posthog.models.integration import Integration
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, generate_random_token_secret, hash_key_value
from posthog.settings import CLICKHOUSE_PER_TEAM_QUERY_SETTINGS
from posthog.test.persons import create_person
from posthog.uuidt import UUIDT

from products.access_control.backend.facade.testing import (
    PropertyAccess,
    create_access_control,
    set_member_property_access,
)
from products.messaging.backend.facade.contracts import EmailStatsInterval
from products.messaging.backend.models.email_status_sql import (
    EMAIL_STATUS_DATA_TABLE,
    EMAIL_STATUS_EVENTS_DATA_TABLE,
    EMAIL_STATUS_EVENTS_KAFKA_COLUMNS,
)
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.models.transactional_email_key import TransactionalEmailKey
from products.messaging.backend.services.transactional_email_log import MAX_RESULTS_RECIPIENTS, _bucket_starts
from products.workflows.backend.facade.api import set_default_email_sender_if_unset
from products.workflows.backend.facade.models import HogFlow
from products.workflows.backend.facade.team_extension import TeamWorkflowsConfig
from products.workflows.backend.facade.testing import create_workflow_for_test
from products.workflows.backend.facade.transactional_emails import create_code_email_workflow
from products.workflows.backend.facade.writes import destroy_workflow

# `run_failed` is the failure the whole run writes, which ranks below the email step's own failure.
RANK = {
    "scheduled": 0,
    "queued": 0,
    "run_failed": 1,
    "failed": 2,
    "sent": 3,
    "delivered": 5,
    "bounced": 6,
    "complained": 7,
    "opened": 8,
    "clicked": 9,
}
# ClickHouse evaluates retention against its own clock, even while the test freezes Python time.
NOW = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
THIS_SEND = "this send"
ANOTHER_SEND = "another send"
SLOW_SEND_MINUTES_AGO = 12 * 24 * 60
DELAYED_SEND_MINUTES_AGO = 15 * 24 * 60
IMPACT_COUNTS = {
    "sent": 10,
    "delivered": 8,
    "opened": 6,
    "clicked": 5,
    "not_clicked": 2,
    "untracked": 2,
    "clicks_untracked": 1,
    "window_days": 7,
    "sessions": 2,
    "sessions_capped_at": None,
    "link_tagging_enabled": True,
}
LONG_ID_SENDS = 20
CLICKED_SENDS_PAST_ONE_BATCH = 60
SMALL_MAX_QUERY_SIZE = 16 * 1024
TIED_SENDS = 30
SENDS_PAST_THE_CAP = 10_001
QUERY_SIZE_FOR_EVERY_CAPPED_SEND = 4 * 1024 * 1024
SENDS_PAST_ONE_QUERY = 120
EXPIRED_MINUTES_AGO = 30 * 24 * 60 + 60


def _wire_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _upcoming_new_york_fall_back() -> datetime:
    year = NOW.year if NOW.month < 11 else NOW.year + 1
    first_of_november = datetime(year, 11, 1, 6, tzinfo=UTC)
    return first_of_november + timedelta(days=(6 - first_of_november.weekday()) % 7)


def _action_of(name: str) -> str:
    return "email-step" if name.startswith("workflow email") else "transactional_email"


class TransactionalEmailLogHelpers:
    team: Team
    organization: Organization
    organization_membership: OrganizationMembership
    workflow_id: str

    def _send(
        self,
        minutes_ago: int,
        recipient: str,
        statuses: Sequence[tuple[str, float, str]],
        *,
        team: Team | None = None,
        workflow_id: str | None = None,
        domain: str = "mail.example.com",
        keyed: bool = False,
        status_consumer_behind: bool = False,
        events_consumer_behind: bool = False,
        first: str = "queued",
        message_id: str | None = None,
        at: datetime | None = None,
    ) -> str:
        queued_at = at or NOW - timedelta(minutes=minutes_ago)
        message_id = message_id or (
            str(uuid5(NAMESPACE_URL, f"{recipient}/{minutes_ago}"))
            if keyed
            else str(UUIDT(unix_time_ms=int(queued_at.timestamp() * 1000)))
        )
        rows = [(first, 0, ""), *statuses]
        if keyed and not status_consumer_behind:
            # Both tables read the same topic, and a keyed id is found through email_status's sort key.
            sync_execute(
                f"""
                INSERT INTO {EMAIL_STATUS_DATA_TABLE}
                    (team_id, message_id, status, version, created_at, status_at, _timestamp, _offset, _partition)
                VALUES
                """,
                [
                    {
                        "team_id": (team or self.team).id,
                        "message_id": message_id,
                        "status": "queued",
                        "version": int(queued_at.timestamp() * 1000),
                        "created_at": queued_at,
                        "status_at": queued_at,
                        "_timestamp": queued_at,
                        "_offset": 0,
                        "_partition": 0,
                    }
                ],
            )
        if events_consumer_behind:
            return message_id
        sync_execute(
            f"""
            INSERT INTO {EMAIL_STATUS_EVENTS_DATA_TABLE}
                (team_id, message_id, status, version, created_at, status_at, reason, recipient, function_id,
                 sending_domain, _timestamp, _offset, _partition)
            VALUES
            """,
            [
                {
                    "team_id": (team or self.team).id,
                    "message_id": message_id,
                    "status": "failed" if row_status == "run_failed" else row_status,
                    "version": RANK[row_status] * 2**48
                    + int((queued_at + timedelta(seconds=seconds)).timestamp() * 1000),
                    "created_at": queued_at,
                    "status_at": queued_at + timedelta(seconds=seconds),
                    "reason": reason,
                    "recipient": recipient if row_status == first else "",
                    "function_id": (workflow_id or self.workflow_id) if row_status == first else "",
                    "sending_domain": domain if row_status == "sent" else "",
                    "_timestamp": queued_at,
                    "_offset": 0,
                    "_partition": 0,
                }
                for row_status, seconds, reason in rows
            ],
        )
        return message_id

    def _clicked_sends(self, count: int, minutes_ago: int) -> None:
        queued_at = NOW - timedelta(minutes=minutes_ago)
        statuses = [("queued", 0), ("sent", 1), ("delivered", 2), ("clicked", 60)]
        sync_execute(
            f"""
            INSERT INTO {EMAIL_STATUS_EVENTS_DATA_TABLE}
                (team_id, message_id, status, version, created_at, status_at, reason, recipient, function_id,
                 sending_domain, _timestamp, _offset, _partition)
            VALUES
            """,
            [
                {
                    "team_id": self.team.id,
                    "message_id": message_id,
                    "status": row_status,
                    "version": RANK[row_status] * 2**48
                    + int((queued_at + timedelta(seconds=seconds)).timestamp() * 1000),
                    "created_at": queued_at,
                    "status_at": queued_at + timedelta(seconds=seconds),
                    "reason": "",
                    "recipient": f"bulk-{n}@example.com" if row_status == "queued" else "",
                    "function_id": self.workflow_id if row_status == "queued" else "",
                    "sending_domain": "mail.example.com" if row_status == "sent" else "",
                    "_timestamp": queued_at,
                    "_offset": 0,
                    "_partition": 0,
                }
                for n, message_id in enumerate(str(UUIDT()) for _ in range(count))
                for row_status, seconds in statuses
            ],
        )

    def _record_distinct_id(
        self,
        message_id: str,
        distinct_id: str,
        recipient: str,
        sent_at: datetime,
        *,
        person_id: str = "",
        action_id: str = "transactional_email",
        workflow_id: str | None = None,
    ) -> None:
        sync_execute(
            """
            INSERT INTO message_assets_data
                (team_id, function_kind, function_id, parent_run_id, invocation_id, action_id, kind, distinct_id,
                 person_id, recipient, subject, status, sent_at, version, is_deleted, html)
            VALUES
            """,
            [
                {
                    "team_id": self.team.id,
                    "function_kind": "hog_flow",
                    "function_id": workflow_id or self.workflow_id,
                    "parent_run_id": "",
                    "invocation_id": message_id,
                    "action_id": action_id,
                    "kind": "email",
                    "distinct_id": distinct_id,
                    "person_id": person_id,
                    "recipient": recipient,
                    "subject": "Reset",
                    "status": "sent",
                    "sent_at": sent_at,
                    "version": 1,
                    "is_deleted": 0,
                    "html": "",
                }
            ],
        )

    def _url(self, suffix: str = "") -> str:
        return f"/api/projects/{self.team.id}/transactional_email_log/{suffix}"

    def _record_person_emails(self, sends: Mapping[str, tuple[int, str, str | None]]) -> str:
        person = create_person(team=self.team, distinct_ids=["jane"])
        for name, (minutes_ago, message_id, workflow_id) in sends.items():
            self._record_distinct_id(
                message_id,
                "jane",
                "jane@example.com",
                NOW - timedelta(minutes=minutes_ago, seconds=-1),
                person_id=str(person.uuid),
                action_id=_action_of(name),
                workflow_id=workflow_id,
            )
        return f"/api/projects/{self.team.id}/persons/{person.uuid}/emails/"

    def _deny_member(self, resource: str, resource_id: str | None = None) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        create_access_control(
            team_id=self.team.id,
            resource=resource,
            resource_id=resource_id,
            access_level="none",
            organization_member_id=self.organization_membership.id,
        )

    @contextmanager
    def _org_query_slots_full(self) -> Iterator[None]:
        # Tests run with the limiter off, so it is switched on to hold the organization's real slots.
        with patch("posthog.clickhouse.client.limit.TEST", False), ExitStack() as slots:
            for _ in range(DEFAULT_APP_ORG_CONCURRENT_QUERIES):
                slots.enter_context(app_org_concurrency_slot(self.team))
            yield


@time_machine.travel(NOW, tick=False)
@patch(
    "products.messaging.backend.presentation.views.message_templates.posthoganalytics.feature_enabled",
    return_value=True,
)
class TestTransactionalEmailLog(TransactionalEmailLogHelpers, ClickhouseTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        self.workflow_id = create_workflow_for_test(team_id=self.team.id, name="Password reset").id
        self.template = MessageTemplate.objects.create(
            team=self.team, name="Password reset", transactional_hog_flow_id=self.workflow_id
        )

    def test_lists_sends_newest_first_and_an_open_never_hides_a_bounce(self, _flag):
        oldest = self._send(30, "a@example.com", [("sent", 1, ""), ("delivered", 2, ""), ("opened", 60, "")])
        bounced = self._send(20, "b@example.com", [("sent", 1, ""), ("bounced", 2, "hard"), ("opened", 90, "")])
        newest = self._send(10, "c@example.com", [("sent", 1, ""), ("clicked", 30, "")])
        self._send(5, "other@example.com", [("sent", 1, "")], team=Team.objects.create(organization=self.organization))

        response = self.client.get(self._url())

        assert response.status_code == status.HTTP_200_OK, response.json()
        results = response.json()["results"]
        assert [(r["message_id"], r["status"], r["reason"], r["opened"], r["clicked"]) for r in results] == [
            (newest, "sent", None, False, True),
            (bounced, "bounced", "hard", True, False),
            (oldest, "delivered", None, True, False),
        ]
        assert results[0]["template_name"] == "Password reset"
        assert results[0]["sending_domain"] == "mail.example.com"

    @parameterized.expand([("transactional_email_paused", "template"), ("sender_not_verified", "code")])
    def test_lists_a_send_the_api_refused(self, _flag, reason, route):
        MessageTemplate.objects.filter(id=self.template.id).update(
            key="password-reset", content={"email": {"subject": "Reset your password", "html": "<p>Reset</p>"}}
        )
        if route == "template":
            client = self.client
            url = f"/api/projects/{self.team.id}/messaging_templates/{self.template.id}/send/"
            body = {"to": "refused@example.com", "identifiers": {"distinct_id": "refused"}}
        else:
            HogFlow.objects.filter(team=self.team, id=self.workflow_id).update(status="active")
            sender = Integration.objects.create(
                team=self.team, kind="email", integration_id="hello@example.com", config={"verified": True}
            )
            set_default_email_sender_if_unset(self.team.id, sender.id)
            client = self._secret_key_client()
            url = f"/api/projects/{self.team.id}/messaging/send/email/"
            body = {
                "to": "refused@example.com",
                "distinct_id": "refused",
                "template_key": "password-reset",
                "subject": "Reset your password",
                "html": "<p>Reset</p>",
                "from": "security@example.org",
            }
        produced: list[str] = []
        with patch.object(
            KafkaProducerForTests,
            "produce",
            lambda _producer, topic, value, **_kwargs: (
                produced.append(value.decode()) if topic == KAFKA_EMAIL_STATUS else None
            ),
        ):
            refused = client.post(url, body, format="json")
        assert (refused.status_code, refused.json()["code"]) == (status.HTTP_400_BAD_REQUEST, reason)
        sync_execute(
            f"""
            INSERT INTO {EMAIL_STATUS_EVENTS_DATA_TABLE}
            SELECT *, now64(6), 0, 0 FROM format(JSONEachRow, %(structure)s, %(rows)s)
            """,
            {"structure": EMAIL_STATUS_EVENTS_KAFKA_COLUMNS, "rows": "\n".join(produced)},
        )

        filtered = self.client.get(self._url(), {"status": "failed", "reason": reason})
        unfiltered = self.client.get(self._url())

        assert [
            [(r["recipient"], r["status"], r["reason"], r["template_name"]) for r in response.json()["results"]]
            for response in (filtered, unfiltered)
        ] == [[("refused@example.com", "failed", reason, "Password reset")]] * 2

    def _secret_key_client(self) -> APIClient:
        raw_token = generate_random_token_secret()
        ProjectSecretAPIKey.objects.create(
            team=self.team,
            label="transactional email",
            secure_value=hash_key_value(raw_token),
            scopes=["hog_flow:write"],
            mask_value=f"{raw_token[:4]}...{raw_token[-4:]}",
        )
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_token}")
        return client

    @parameterized.expand([("restricted", 403), ("granted", 200), ("admin", 200)])
    def test_send_list_follows_property_access(self, _flag, access: PropertyAccess, expected: int) -> None:
        set_member_property_access(team=self.team, membership=self.organization_membership, access=access)
        message_id = self._send(10, "a@example.com", [("sent", 1, "")])

        responses = [
            self.client.get(self._url()),
            self.client.get(self._url(f"{message_id}/")),
            self.client.get(self._url(f"{message_id}/activity/")),
            self.client.get(self._url("stats/")),
            self.client.get(self._url("impact/"), {"workflow_id": self.workflow_id}),
        ]

        assert [response.status_code == 403 for response in responses] == [expected == 403] * 5

    @parameterized.expand(
        [
            ("part_of_the_recipient", {"search": "JANE"}, ["jane@example.com"], False),
            ("status", {"status": "failed"}, ["bob@example.com"], False),
            ("page_size", {"limit": 1}, ["bob@example.com"], True),
            ("second_page", {"limit": 1, "offset": 1}, ["jane@example.com"], False),
            ("search_and_status", {"search": "bob", "status": "failed"}, ["bob@example.com"], False),
            ("status_and_reason", {"status": "failed", "reason": "provider_error"}, ["bob@example.com"], False),
            ("reason_no_send_stopped_for", {"status": "failed", "reason": "sending_paused"}, [], False),
            ("search_with_no_match_for_the_status", {"search": "jane", "status": "failed"}, [], False),
            ("status_past_its_last_send", {"status": "sent", "offset": 1}, [], False),
            ("clicked", {"clicked": "true"}, ["jane@example.com"], False),
            ("not_clicked", {"clicked": "false"}, ["bob@example.com"], False),
            ("clicked_with_search", {"clicked": "true", "search": "bob"}, [], False),
        ]
    )
    def test_filters_the_list(self, _flag, _name, params, expected_recipients, expected_has_more):
        self._send(20, "jane@example.com", [("sent", 1, ""), ("clicked", 5, "")])
        self._send(10, "bob@example.com", [("failed", 1, "provider_error")])

        response = self.client.get(self._url(), params)

        assert [r["recipient"] for r in response.json()["results"]] == expected_recipients
        assert response.json()["has_more"] == expected_has_more

    def test_finds_sends_by_reason_alone_past_the_newest_page(self, _flag):
        self._send(60, "bob@example.com", [("failed", 1, "provider_error")])
        for minutes in range(10, 15):
            self._send(minutes, f"newer-{minutes}@example.com", [("sent", 1, "")])

        response = self.client.get(self._url(), {"reason": "provider_error", "limit": "1"})

        assert [r["recipient"] for r in response.json()["results"]] == ["bob@example.com"]

    @parameterized.expand(
        [("transactional_email_paused",), ("sandbox_recipient_not_member",), ("sender_not_verified",)]
    )
    def test_finds_a_refused_send_by_its_reason_and_leaves_out_other_failures(self, _flag, reason):
        self._send(20, "bob@example.com", [("failed", 1, "provider_error")])
        self._send(10, "refused@example.com", [("failed", 0, reason)])

        response = self.client.get(self._url(), {"status": "failed", "reason": reason})

        assert [(r["recipient"], r["reason"]) for r in response.json()["results"]] == [("refused@example.com", reason)]

    @parameterized.expand(
        [("uuidt", False, False), ("keyed", True, False), ("keyed_status_consumer_behind", True, True)]
    )
    def test_finds_a_send_by_message_id_only_inside_the_date_range(self, _flag, _name, keyed, status_consumer_behind):
        message_id = self._send(
            60, "jane@example.com", [("sent", 1, "")], keyed=keyed, status_consumer_behind=status_consumer_behind
        )
        self._send(10, "bob@example.com", [("sent", 1, "")])

        inside = self.client.get(self._url(), {"search": message_id}).json()
        outside = self.client.get(
            self._url(), {"search": message_id, "date_from": (NOW - timedelta(minutes=30)).isoformat()}
        ).json()

        assert [r["message_id"] for r in inside["results"]] == [message_id]
        assert outside["results"] == []

    @parameterized.expand(
        [
            ("list", ""),
            ("stats", "stats/?group_by=template"),
            ("stats_over_time", "stats_over_time/"),
            ("results", "results/?event=purchase&workflow_id={workflow_id}"),
            ("impact_sessions", "impact_sessions/?workflow_id={workflow_id}"),
            ("detail", "0d9c1f6e-6f2a-5b1e-9c1a-2f6b4c1d8e3a/"),
        ]
    )
    def test_a_full_query_slot_answers_429(self, _flag, _name, path):
        with self._org_query_slots_full():
            response = self.client.get(self._url(path.format(workflow_id=self.workflow_id)))

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS, response.json()

    @parameterized.expand(
        [("uuidt", False, False), ("keyed", True, False), ("keyed_status_consumer_behind", True, True)]
    )
    def test_shows_one_send_with_its_timeline(self, _flag, _name, keyed, status_consumer_behind):
        message_id = self._send(
            10,
            "jane@example.com",
            [("failed", 1, "provider_error"), ("run_failed", 2, "hog_error")],
            keyed=keyed,
            status_consumer_behind=status_consumer_behind,
        )

        response = self.client.get(self._url(f"{message_id}/"))

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert (body["status"], body["reason"]) == ("failed", "provider_error")
        # A failed email step also fails its run, and that second failure says less.
        assert [(event["kind"], event["reason"]) for event in body["timeline"]] == [
            ("queued", None),
            ("failed", "provider_error"),
        ]

    @override_settings(CLICKHOUSE_EVENTS_ONLINE_HOST="events-cluster.invalid")
    def test_a_persons_emails_say_which_sends_their_send_page_opens(self, _flag):
        restricted = create_workflow_for_test(team_id=self.team.id, name="Payroll").id
        sent = [("sent", 1, "")]
        send_delay_minutes = 24 * 60
        expired_send_asset_minutes_ago = EXPIRED_MINUTES_AGO - send_delay_minutes
        delayed_sent = [("sent", send_delay_minutes * 60 + 1, "")]
        three_hours_ago = self._send(180, "jane@example.com", sent)
        sends: dict[str, tuple[int, str, str | None]] = {
            "keyed a week ago": (7 * 24 * 60, self._send(7 * 24 * 60, "jane@example.com", sent, keyed=True), None),
            "keyed, not in email_status yet": (
                10,
                self._send(10, "jane@example.com", sent, keyed=True, status_consumer_behind=True),
                None,
            ),
            "keyed, not in the log yet": (
                30,
                self._send(30, "jane@example.com", sent, keyed=True, events_consumer_behind=True),
                None,
            ),
            "sent three hours ago": (180, three_hours_ago, None),
            "workflow email of that run": (180, three_hours_ago, None),
            "of a denied workflow": (20, self._send(20, "jane@example.com", sent, workflow_id=restricted), restricted),
            "only opened, no delivery status": (40, self._send(40, "jane@example.com", [], first="opened"), None),
            "past the log's 30 days, still stored": (
                expired_send_asset_minutes_ago,
                self._send(EXPIRED_MINUTES_AGO, "jane@example.com", delayed_sent),
                None,
            ),
            "keyed, past the log's 30 days, still stored": (
                expired_send_asset_minutes_ago,
                self._send(EXPIRED_MINUTES_AGO, "jane@example.com", delayed_sent, keyed=True),
                None,
            ),
            "workflow email": (
                3 * 24 * 60,
                str(UUIDT(unix_time_ms=int((NOW - timedelta(days=3)).timestamp() * 1000))),
                None,
            ),
        }
        url = self._record_person_emails(sends)
        self._deny_member("hog_flow", resource_id=restricted)

        with override_instance_config("CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA_TEAMS", str(self.team.pk)):
            response = self.client.get(f"{url}?after=-60d")
            details = {
                name: self.client.get(self._url(f"{message_id}/")).status_code
                for name, (_, message_id, _) in sends.items()
                if _action_of(name) == "transactional_email"
            }

        assert response.status_code == status.HTTP_200_OK, response.json()
        listed = {
            (row["invocation_id"], row["action_id"]): row["in_transactional_email_log"] for row in response.json()
        }
        assert {name: listed[(message_id, _action_of(name))] for name, (_, message_id, _) in sends.items()} == {
            "keyed a week ago": True,
            "keyed, not in email_status yet": True,
            "keyed, not in the log yet": False,
            "sent three hours ago": True,
            "workflow email of that run": None,
            "of a denied workflow": False,
            "only opened, no delivery status": False,
            "past the log's 30 days, still stored": False,
            "keyed, past the log's 30 days, still stored": False,
            "workflow email": None,
        }
        assert details == {
            name: status.HTTP_200_OK if listed[(message_id, "transactional_email")] else status.HTTP_404_NOT_FOUND
            for name, (_, message_id, _) in sends.items()
            if name in details
        }

    def test_a_persons_emails_say_what_the_log_keeps_for_a_page_past_one_query(self, _flag):
        sends = {
            f"send {minutes_ago}": (minutes_ago, self._send(minutes_ago, "jane@example.com", [("sent", 1, "")]), None)
            for minutes_ago in range(10, 10 + SENDS_PAST_ONE_QUERY)
        }
        url = self._record_person_emails(sends)

        with patch.dict(
            CLICKHOUSE_PER_TEAM_QUERY_SETTINGS, {str(self.team.id): {"max_query_size": SMALL_MAX_QUERY_SIZE}}
        ):
            response = self.client.get(f"{url}?limit={SENDS_PAST_ONE_QUERY}")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [row["in_transactional_email_log"] for row in response.json()] == [True] * SENDS_PAST_ONE_QUERY

    @parameterized.expand(
        [
            ("a_token_without_workflow_access", ["person:read"], None, None),
            ("a_token_with_it", ["person:read", "hog_flow:read"], None, True),
            ("a_member_denied_workflows_who_made_this_one", ["person:read", "hog_flow:read"], "none", None),
            ("a_member_denied_workflows_but_granted_this_one", ["person:read", "hog_flow:read"], "viewer", True),
        ]
    )
    def test_a_persons_emails_say_what_the_log_keeps_only_to_a_reader_of_the_log(
        self, _flag, _name, scopes, access_to_this_workflow, expected
    ):
        own_workflow = create_workflow_for_test(team_id=self.team.id, name="Mine", created_by_id=self.user.id).id
        message_id = self._send(10, "jane@example.com", [("sent", 1, "")], workflow_id=own_workflow)
        url = self._record_person_emails({"a send": (10, message_id, own_workflow)})
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="scoped", user=self.user, secure_value=hash_key_value(key), scopes=scopes)
        if access_to_this_workflow is not None:
            self._deny_member("hog_flow")
        if access_to_this_workflow == "viewer":
            create_access_control(
                team_id=self.team.id,
                resource="hog_flow",
                resource_id=own_workflow,
                access_level="viewer",
                organization_member_id=self.organization_membership.id,
            )
        # The log's pages no longer sit behind a flag, so the list must say true with every flag off.
        _flag.return_value = False

        response = self.client.get(url, headers={"authorization": f"Bearer {key}"})
        detail = self.client.get(self._url(f"{message_id}/"), headers={"authorization": f"Bearer {key}"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [row["in_transactional_email_log"] for row in response.json()] == [expected]
        assert (detail.status_code == status.HTTP_200_OK) == (expected is True), detail.json()

    def test_a_persons_emails_load_without_the_field_while_the_logs_query_slots_are_full(self, _flag):
        message_id = self._send(10, "jane@example.com", [("sent", 1, "")])
        url = self._record_person_emails({"a send": (10, message_id, self.workflow_id)})

        with self._org_query_slots_full():
            response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [row["in_transactional_email_log"] for row in response.json()] == [None]

    def test_a_persons_emails_load_without_the_field_when_the_workflow_lookup_fails(self, _flag):
        message_id = self._send(10, "jane@example.com", [("sent", 1, "")])
        url = self._record_person_emails({"a send": (10, message_id, self.workflow_id)})

        def fail_the_workflow_reads_but_the_names(execute, sql, params, many, context):
            # The rows show the workflows' names whether or not the field loads, so only the other reads fail.
            if '"posthog_hogflow"' in sql and '"posthog_hogflow"."name"' not in sql:
                raise OperationalError("server closed the connection unexpectedly")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(fail_the_workflow_reads_but_the_names):
            response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [row["in_transactional_email_log"] for row in response.json()] == [None]

    def test_a_persons_emails_load_without_the_field_when_the_log_read_fails(self, _flag):
        message_id = self._send(10, "jane@example.com", [("sent", 1, "")])
        url = self._record_person_emails({"a send": (10, message_id, self.workflow_id)})
        timeout = wrap_clickhouse_query_error(ServerException("Timeout exceeded", code=159))

        def time_out_the_email_status_reads(query, *args, **kwargs):
            if "email_status" in query:
                raise timeout
            return sync_execute(query, *args, **kwargs)

        with (
            patch(
                "products.messaging.backend.services.transactional_email_log.sync_execute",
                side_effect=time_out_the_email_status_reads,
            ),
            patch(
                "products.messaging.backend.services.transactional_email_status.sync_execute",
                side_effect=time_out_the_email_status_reads,
            ),
        ):
            response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [row["in_transactional_email_log"] for row in response.json()] == [None]

    def test_shows_the_latest_attempt_of_a_key_refused_the_day_before(self, _flag):
        message_id = self._send(60 * 24, "jane@example.com", [("failed", 1, "recipient_suppressed")], keyed=True)
        self._send(10, "jane@example.com", [], keyed=True, first="scheduled", message_id=message_id)

        response = self.client.get(self._url(f"{message_id}/"))

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert (body["status"], body["reason"]) == ("queued", None)
        assert [event["kind"] for event in body["timeline"]] == ["queued"]

    def test_shows_a_send_with_tracking_off_as_sent_without_a_reason(self, _flag):
        message_id = self._send(10, "jane@example.com", [("sent", 1, "untracked"), ("delivered", 2, "")])
        sent_id = self._send(5, "bob@example.com", [("sent", 1, "untracked")])
        clicks_off_id = self._send(4, "kim@example.com", [("sent", 1, "clicks_untracked"), ("opened", 2, "")])
        relayed_id = self._send(3, "ann@example.com", [("sent", 1, "relayed")])

        body = self.client.get(self._url(f"{sent_id}/")).json()
        delivered_body = self.client.get(self._url(f"{message_id}/")).json()
        clicks_off_body = self.client.get(self._url(f"{clicks_off_id}/")).json()
        relayed_body = self.client.get(self._url(f"{relayed_id}/")).json()

        assert (body["status"], body["reason"]) == ("sent", None)
        assert [b["tracking"] for b in (body, delivered_body, clicks_off_body, relayed_body)] == [
            {"opens": False, "clicks": False},
            {"opens": False, "clicks": False},
            {"opens": True, "clicks": False},
            {"opens": True, "clicks": True},
        ]
        assert [(event["kind"], event["reason"]) for event in body["timeline"]] == [("queued", None), ("sent", None)]
        assert [(event["kind"], event["reason"]) for event in clicks_off_body["timeline"]] == [
            ("queued", None),
            ("sent", None),
            ("opened", None),
        ]
        assert [(event["kind"], event["reason"]) for event in delivered_body["timeline"]] == [
            ("queued", None),
            ("sent", None),
            ("delivered", None),
        ]
        assert (relayed_body["status"], relayed_body["reason"]) == ("sent", "relayed")
        assert [(event["kind"], event["reason"]) for event in relayed_body["timeline"]] == [
            ("queued", None),
            ("sent", "relayed"),
        ]
        listed = self.client.get(self._url()).json()["results"]
        assert [(row["recipient"], row["status"], row["reason"]) for row in listed] == [
            ("ann@example.com", "sent", "relayed"),
            ("kim@example.com", "sent", None),
            ("bob@example.com", "sent", None),
            ("jane@example.com", "delivered", None),
        ]
        assert self.client.get(self._url(), {"reason": "untracked"}).json()["results"] == []
        assert self.client.get(self._url(), {"reason": "clicks_untracked"}).json()["results"] == []
        assert [row["message_id"] for row in self.client.get(self._url(), {"reason": "relayed"}).json()["results"]] == [
            relayed_id
        ]

    def test_counts_a_scheduled_send_that_went_out_with_tracking_off(self, _flag):
        sent_id = self._send(60, "jane@example.com", [("sent", 3600, "untracked")], first="scheduled")
        self._send(30, "bob@example.com", [], first="scheduled")

        listed = self.client.get(self._url()).json()["results"]
        detail = self.client.get(self._url(f"{sent_id}/")).json()
        by_template = self.client.get(self._url("stats/")).json()["results"]
        impact = self._impact()

        assert [(row["recipient"], row["status"], row["reason"]) for row in listed] == [
            ("bob@example.com", "queued", None),
            ("jane@example.com", "sent", None),
        ]
        assert [(event["kind"], event["reason"]) for event in detail["timeline"]] == [("queued", None), ("sent", None)]
        assert [(r["sent"], r["failed"]) for r in by_template] == [(1, 0)]
        assert (impact["sent"], impact["untracked"]) == (1, 1)

    def test_looks_past_email_status_only_for_a_recent_keyed_send(self, _flag):
        # Missing from email_status hours after it was queued, a send is gone, not waiting on a lagging consumer.
        message_id = self._send(180, "jane@example.com", [("sent", 1, "")], keyed=True, status_consumer_behind=True)

        response = self.client.get(self._url(f"{message_id}/"))

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()

    def test_a_status_delivered_twice_shows_once(self, _flag):
        message_id = self._send(
            10, "jane@example.com", [("sent", 1, ""), ("clicked", 2, ""), ("clicked", 2, ""), ("clicked", 3, "")]
        )

        body = self.client.get(self._url(f"{message_id}/")).json()

        assert [event["kind"] for event in body["timeline"]] == ["queued", "sent", "clicked", "clicked"]

    @parameterized.expand(
        [
            (f"{case}_{name}", statuses, name, shown_as, timeline)
            for case, statuses, shown_as, timeline in (
                ("waiting", [], "queued", ["queued"]),
                ("sent", [("sent", 3600, "")], "sent", ["queued", "sent"]),
                ("rescheduled", [("scheduled", 60, ""), ("scheduled", 120, "")], "queued", ["queued"]),
            )
            for name in ("default_list", "recipient_search", "workflow_filter", "status_filter")
        ]
    )
    def test_lists_a_scheduled_send_as_waiting_until_it_goes_out(
        self, _flag, _name, statuses, listed_by, shown_as, timeline
    ):
        message_id = self._send(10, "jane@example.com", statuses, first="scheduled")
        params = {
            "default_list": {},
            "recipient_search": {"search": "jane"},
            "workflow_filter": {"workflow_id": str(self.workflow_id)},
            "status_filter": {"status": shown_as},
        }[listed_by]

        listed = self.client.get(self._url(), params).json()["results"]
        detail = self.client.get(self._url(f"{message_id}/")).json()

        assert [(r["message_id"], r["status"], r["recipient"]) for r in listed] == [
            (message_id, shown_as, "jane@example.com")
        ]
        assert [event["kind"] for event in detail["timeline"]] == timeline
        assert datetime.fromisoformat(detail["timeline"][0]["at"]) == NOW - timedelta(minutes=10)
        assert listed[0]["status_at"] == detail["timeline"][-1]["at"]

    @parameterized.expand(
        [
            ("a_queued_row_delivered_twice", "queued", [("queued", 0, "")]),
            (
                "a_send_rescheduled_three_times",
                "scheduled",
                [("scheduled", 60, ""), ("scheduled", 120, ""), ("scheduled", 180, "")],
            ),
        ]
    )
    def test_a_send_with_a_repeated_first_row_takes_one_place_on_a_page(self, _flag, _name, first, repeats):
        self._send(20, "older@example.com", repeats, first=first)
        self._send(10, "newer@example.com", repeats, first=first)

        first_page = self.client.get(self._url(), {"limit": 1}).json()
        second_page = self.client.get(self._url(), {"limit": 1, "offset": 1}).json()

        assert [r["recipient"] for r in first_page["results"]] == ["newer@example.com"]
        assert first_page["has_more"] is True
        assert [r["recipient"] for r in second_page["results"]] == ["older@example.com"]
        assert second_page["has_more"] is False

    @parameterized.expand(
        [
            ("list", "", ["hog_flow:read"], "person:read"),
            ("retrieve", "{message_id}/", ["hog_flow:read"], "person:read"),
            ("activity", "{message_id}/activity/", ["hog_flow:read", "person:read"], "query:read"),
            ("stats_over_time", "stats_over_time/", ["query:read"], "hog_flow:read"),
            (
                "results",
                "results/?event=purchase&workflow_id={workflow_id}",
                ["hog_flow:read", "person:read"],
                "query:read",
            ),
            ("impact", "impact/?workflow_id={workflow_id}", ["hog_flow:read", "person:read"], "query:read"),
            (
                "impact_sessions",
                "impact_sessions/?workflow_id={workflow_id}",
                ["hog_flow:read", "person:read"],
                "query:read",
            ),
        ]
    )
    def test_a_token_needs_the_scope_for_the_data_it_reads(self, _flag, _name, path, scopes, missing_scope):
        message_id = self._send(10, "jane@example.com", [("sent", 1, "")])
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(label="scoped", user=self.user, secure_value=hash_key_value(key), scopes=scopes)

        response = self.client.get(
            self._url(path.format(message_id=message_id, workflow_id=self.workflow_id)),
            headers={"authorization": f"Bearer {key}"},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert missing_scope in response.json()["detail"]

    @parameterized.expand([("another_projects_send", True), ("a_deleted_template", False)])
    def test_hides_what_the_project_cannot_see(self, _flag, _name, other_team):
        team = Team.objects.create(organization=self.organization) if other_team else None
        message_id = self._send(10, "jane@example.com", [("sent", 1, "")], team=team)
        self.template.deleted = True
        self.template.save()

        response = self.client.get(self._url(f"{message_id}/"))

        if other_team:
            assert response.status_code == status.HTTP_404_NOT_FOUND
        else:
            assert (response.json()["template_id"], response.json()["template_name"]) == (None, "")

    @parameterized.expand([("listed_ids", 100), ("too_many_ids_to_list", 1)])
    def test_shows_what_the_recipient_did_around_the_send(self, _flag, _name, max_distinct_ids):
        create_person(team=self.team, distinct_ids=["jane", "jane-anonymous"])
        create_person(team=self.team, distinct_ids=["someone-else"])
        message_id = self._send(3 * 24 * 60, "jane@example.com", [("sent", 1, ""), ("clicked", 300, "")])
        sent_at = NOW - timedelta(days=3) + timedelta(seconds=1)
        self._record_distinct_id(message_id, "jane", "jane@example.com", sent_at)
        for event, distinct_id, offset, session_id in [
            ("$pageview", "jane-anonymous", -timedelta(hours=2), "before"),
            ("$feature_flag_called", "jane", -timedelta(hours=1), "before"),
            ("$feature_flag_called", "jane", -timedelta(minutes=1), "ongoing"),
            ("$pageview", "jane", timedelta(minutes=2), "ongoing"),
            ("$pageview", "jane", timedelta(minutes=5), "after"),
            ("upgraded_plan", "jane", timedelta(minutes=6), "after"),
            ("invoice_paid", "jane", timedelta(minutes=10), None),
            ("$pageview", "someone-else", timedelta(minutes=7), "other"),
            ("$pageview", "jane", timedelta(days=8), "much-later"),
        ]:
            _create_event(
                team=self.team,
                event=event,
                distinct_id=distinct_id,
                timestamp=sent_at + offset,
                properties={"$session_id": session_id} if session_id else {},
            )
        _create_event(
            team=self.team,
            event="$autocapture",
            distinct_id="jane",
            timestamp=sent_at + timedelta(minutes=5, seconds=30),
            properties={"$session_id": "after", "$event_type": "click", "$pathname": "/billing"},
            elements=[Element(tag_name="button", text="Upgrade", nth_child=0, nth_of_type=0)],
        )
        flush_persons_and_events()

        with patch(
            "products.messaging.backend.services.transactional_email_activity.MAX_DISTINCT_IDS", max_distinct_ids
        ):
            response = self.client.get(self._url(f"{message_id}/activity/"))

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["distinct_id"] == "jane"
        assert datetime.fromisoformat(body["sent_at"]) == sent_at
        assert [(e["event"], e["session_id"]) for e in body["before"]] == [("$pageview", "before")]
        assert [(e["event"], e["session_id"]) for e in body["after"]] == [
            ("$pageview", "ongoing"),
            ("$pageview", "after"),
            ("$autocapture", "after"),
            ("upgraded_plan", "after"),
            ("invoice_paid", None),
        ]
        click = body["after"][2]
        assert (click["event_type"], click["pathname"]) == ("click", "/billing")
        assert 'text="Upgrade"' in click["elements_chain"]
        assert [(s["session_id"], s["event_count"], s["started_after_send"]) for s in body["sessions"]] == [
            ("before", 1, False),
            ("ongoing", 1, False),
            ("after", 3, True),
        ]

    def test_shows_the_activity_of_a_recipient_without_a_person_profile(self, _flag):
        message_id = self._send(3 * 24 * 60, "visitor@example.com", [("sent", 1, "")])
        sent_at = NOW - timedelta(days=3) + timedelta(seconds=1)
        self._record_distinct_id(message_id, "visitor", "visitor@example.com", sent_at)
        _create_event(
            team=self.team, event="$pageview", distinct_id="visitor", timestamp=sent_at + timedelta(minutes=5)
        )
        flush_persons_and_events()

        body = self.client.get(self._url(f"{message_id}/activity/")).json()

        assert [e["event"] for e in body["after"]] == ["$pageview"]

    @parameterized.expand(
        [
            (
                "every click with its link",
                "UTC",
                "jane",
                NOW - timedelta(days=3),
                [1200, 1500, 1800.57],
                [
                    (THIS_SEND, "jane", 1200, None),
                    (THIS_SEND, "jane", 1200, "https://example.com/billing"),
                    (THIS_SEND, "jane", 1200, "https://example.com/billing"),
                    (ANOTHER_SEND, "jane", 1500, "https://example.com/other-send"),
                    (THIS_SEND, "someone-else", 1500, "https://example.com/someone-else"),
                    (THIS_SEND, "jane", 1500.0005, "https://example.com/another-instant"),
                    (THIS_SEND, "jane", 1800.57, "https://example.com/docs"),
                ],
                [(1200, "https://example.com/billing"), (1500, None), (1800.57, "https://example.com/docs")],
                False,
            ),
            (
                "the newest 200 clicks",
                "UTC",
                "jane",
                NOW - timedelta(days=3),
                [1000 + i for i in range(201)],
                [],
                [(1001 + i, None) for i in range(200)],
                True,
            ),
            (
                "a click in the repeated hour of a fall-back night",
                "America/New_York",
                "jane",
                _upcoming_new_york_fall_back(),
                [1800],
                [(THIS_SEND, "jane", 1800, "https://example.com/billing")],
                [(1800, "https://example.com/billing")],
                False,
            ),
            (
                "every click of a send that named no distinct ID",
                "UTC",
                "",
                NOW - timedelta(days=3),
                [1200, 1500],
                [(THIS_SEND, "jane", 1200, "https://example.com/billing")],
                [(1200, None), (1500, None)],
                False,
            ),
        ]
    )
    def test_lists_the_newest_clicks_with_their_links(
        self, _flag, _name, timezone, distinct_id, queued_at, click_seconds, events, expected_clicks, expected_has_more
    ):
        self.team.timezone = timezone
        self.team.save()
        message_id = self._send(
            int((NOW - queued_at).total_seconds() // 60),
            "jane@example.com",
            [("sent", 1, ""), *[("clicked", seconds, "") for seconds in click_seconds]],
        )
        if distinct_id:
            self._record_distinct_id(message_id, distinct_id, "jane@example.com", queued_at + timedelta(seconds=1))
        for send, event_distinct_id, seconds, link_url in events:
            _create_event(
                team=self.team,
                event="$workflows_email_link_clicked",
                distinct_id=event_distinct_id,
                timestamp=queued_at + timedelta(seconds=seconds),
                properties={
                    "$workflow_invocation_id": message_id if send == THIS_SEND else str(UUIDT()),
                    **({"$link_url": link_url} if link_url else {}),
                },
            )
        flush_persons_and_events()

        with time_machine.travel(max(NOW, queued_at + timedelta(days=2)), tick=False):
            self.client.force_login(self.user)
            response = self.client.get(self._url(f"{message_id}/activity/"))

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert [(datetime.fromisoformat(c["at"]), c["link_url"]) for c in body["clicks"]] == [
            (queued_at + timedelta(seconds=seconds), link_url) for seconds, link_url in expected_clicks
        ]
        assert body["has_more_clicks"] is expected_has_more

    def test_counts_sends_per_template_and_per_sending_domain(self, _flag):
        self._send(30, "a@example.com", [("sent", 1, ""), ("delivered", 2, ""), ("opened", 60, ""), ("opened", 90, "")])
        self._send(20, "b@example.com", [("sent", 1, ""), ("bounced", 2, "hard")], domain="other.example.com")
        self._send(10, "c@example.com", [("failed", 1, "provider_error")])

        by_template = self.client.get(self._url("stats/")).json()["results"]
        by_domain = self.client.get(self._url("stats/"), {"group_by": "sending_domain"}).json()["results"]

        assert [
            (r["key"], r["label"], r["sent"], r["delivered"], r["bounced"], r["opened"], r["failed"])
            for r in by_template
        ] == [(str(self.template.id), "Password reset", 2, 1, 1, 1, 1)]
        assert [(r["key"], r["sent"], r["bounced"]) for r in by_domain] == [
            ("mail.example.com", 1, 0),
            ("other.example.com", 1, 1),
        ]

    def test_counts_sends_over_time_in_the_project_timezone_with_the_period_before(self, _flag):
        project_timezone = ZoneInfo("Europe/Prague")
        self.team.timezone = project_timezone.key
        self.team.save()
        project_today = NOW.astimezone(project_timezone).date()

        def project_midnight(days_ago: int) -> datetime:
            return datetime.combine(project_today - timedelta(days=days_ago), time.min, tzinfo=project_timezone)

        self._send(
            0,
            "late@example.com",
            [("sent", 1, ""), ("delivered", 2, "")],
            at=project_midnight(2).astimezone(UTC) + timedelta(minutes=30),
        )
        self._send(60 * 26, "a@example.com", [("sent", 1, ""), ("bounced", 2, "hard")])
        self._send(60 * 26, "b@example.com", [("failed", 1, "provider_error")])
        self._send(60 * 24 * 5, "before@example.com", [("sent", 1, ""), ("delivered", 2, "")])

        body = self.client.get(
            self._url("stats_over_time/"), {"date_from": (NOW - timedelta(days=4)).isoformat()}
        ).json()

        assert body["interval"] == "day"
        assert body["timezone"] == "Europe/Prague"
        by_day = {
            bucket["start"]: (bucket["counts"]["sent"], bucket["counts"]["bounced"], bucket["counts"]["failed"])
            for bucket in body["buckets"]
        }
        assert by_day == {
            _wire_timestamp(project_midnight(4)): (0, 0, 0),
            _wire_timestamp(project_midnight(3)): (0, 0, 0),
            _wire_timestamp(project_midnight(2)): (1, 0, 0),
            _wire_timestamp(project_midnight(1)): (1, 1, 1),
            _wire_timestamp(project_midnight(0)): (0, 0, 0),
        }
        assert body["previous"]["sent"] == 1

    def test_compares_the_same_length_of_time_when_the_period_ends_now(self, _flag):
        self._send(61, "in@example.com", [("sent", 1, "")])
        self._send(64, "out@example.com", [("sent", 1, "")])

        body = self.client.get(
            self._url("stats_over_time/"), {"date_from": (NOW - timedelta(hours=1)).isoformat()}
        ).json()

        assert body["previous"]["sent"] == 2
        assert sum(bucket["counts"]["sent"] for bucket in body["buckets"]) == 0

    def test_has_no_earlier_period_when_retention_does_not_cover_it(self, _flag):
        body = self.client.get(
            self._url("stats_over_time/"), {"date_from": (NOW - timedelta(days=30)).isoformat()}
        ).json()

        assert body["previous"] is None

    def test_counts_who_converted_within_the_window_after_their_first_send(self, _flag):
        for distinct_id, sent_minutes_ago in [
            ("converted", 600),
            ("too-late", 600 * 24),
            ("never", 60),
            ("personless", 600),
        ]:
            if distinct_id != "personless":
                create_person(team=self.team, distinct_ids=[distinct_id])
            sync_execute(
                """
                INSERT INTO message_assets_data
                    (team_id, function_kind, function_id, parent_run_id, invocation_id, action_id, kind, distinct_id,
                     person_id, recipient, subject, status, sent_at, version, is_deleted, html)
                VALUES
                """,
                [
                    {
                        "team_id": self.team.id,
                        "function_kind": "hog_flow",
                        "function_id": self.workflow_id,
                        "parent_run_id": "",
                        "invocation_id": str(UUIDT()),
                        "action_id": "transactional_email",
                        "kind": "email",
                        "distinct_id": distinct_id,
                        "person_id": "",
                        "recipient": f"{distinct_id}@example.com",
                        "subject": "Reset",
                        "status": "sent",
                        "sent_at": NOW - timedelta(minutes=sent_minutes_ago),
                        "version": 1,
                        "is_deleted": 0,
                        "html": "",
                    }
                ],
            )
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="converted",
            timestamp=NOW - timedelta(minutes=300),
            properties={"amount": 30},
        )
        for minutes_ago, amount in [(200, 5), (-900, 100)]:
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id="converted",
                timestamp=NOW - timedelta(minutes=minutes_ago),
                properties={"amount": amount},
            )
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="personless",
            timestamp=NOW - timedelta(minutes=300),
            properties={"amount": 20, "$process_person_profile": False},
        )
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="too-late",
            timestamp=NOW - timedelta(minutes=300),
            properties={"amount": 50},
        )
        flush_persons_and_events()

        response = self.client.get(
            self._url("results/"),
            {
                "workflow_id": str(self.workflow_id),
                "event": "purchase",
                "window_days": "1",
                "revenue_property": "amount",
                "date_from": (NOW - timedelta(days=29)).isoformat(),
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == {"recipients": 4, "converted": 2, "revenue": 55.0, "median_hours_to_convert": 5.0}

    def _seed_impact_sends(self) -> dict[str, str]:
        create_person(team=self.team, distinct_ids=["clicker", "clicker-phone"])
        for name in ["early", "slow", "sent-two-days-late", "reader", "late", "bounced", "clicks-off"]:
            create_person(team=self.team, distinct_ids=[name])
        delivered = [("sent", 1, ""), ("delivered", 2, "")]
        clicked_an_hour_in = [*delivered, ("opened", 60, ""), ("clicked", 3600, "")]
        sends = [
            (3_000, "clicker", clicked_an_hour_in, timedelta(minutes=60 + 60 * 24)),
            (2_000, "early", clicked_an_hour_in, timedelta(minutes=10)),
            (
                SLOW_SEND_MINUTES_AGO,
                "slow",
                [*delivered, ("opened", 60, ""), ("clicked", 4 * 86400, "")],
                timedelta(days=9),
            ),
            (1_000, None, clicked_an_hour_in, None),
            (
                DELAYED_SEND_MINUTES_AGO,
                "sent-two-days-late",
                [("sent", 2 * 86400, ""), ("delivered", 2 * 86400 + 1, "")],
                timedelta(days=8),
            ),
            (4_000, "reader", [*delivered, ("opened", 60, "")], timedelta(days=1)),
            (5_000, "late", [("sent", 1, "untracked"), ("delivered", 2, "")], timedelta(days=7, hours=1)),
            (6_000, "bounced", [("sent", 1, "untracked"), ("bounced", 2, "")], timedelta(hours=1)),
            (7_000, None, [("sent", 1, ""), ("clicked", 3600, "")], None),
            (
                8_000,
                "clicks-off",
                [("sent", 1, "clicks_untracked"), ("delivered", 2, ""), ("opened", 60, "")],
                timedelta(hours=1),
            ),
        ]
        message_ids: dict[str, str] = {}
        for minutes_ago, distinct_id, statuses, purchase_after_send in sends:
            message_id = self._send(minutes_ago, f"{distinct_id}@example.com", statuses)
            message_ids[str(distinct_id)] = message_id
            sent_at = NOW - timedelta(minutes=minutes_ago)
            if distinct_id:
                self._record_distinct_id(message_id, distinct_id, f"{distinct_id}@example.com", sent_at)
            if purchase_after_send:
                purchaser = "clicker-phone" if distinct_id == "clicker" else distinct_id
                _create_event(
                    team=self.team, event="purchase", distinct_id=purchaser, timestamp=sent_at + purchase_after_send
                )
        other_workflow = create_workflow_for_test(team_id=self.team.id, name="Welcome").id
        welcome_id = self._send(500, "clicker@example.com", clicked_an_hour_in, workflow_id=other_workflow)
        self._send(400, "reader@example.com", [("sent", 1, "untracked")], workflow_id=other_workflow)
        landings = [
            ("clicker", "clicker-session", message_ids["clicker"]),
            ("clicker", "clicker-session", message_ids["clicker"]),
            ("early", "early-session", message_ids["early"]),
            ("reader", "opened-only-session", message_ids["reader"]),
            ("clicker", "welcome-session", welcome_id),
            ("early", "untagged-session", None),
        ]
        for distinct_id, session_id, run_id in landings:
            self._land(distinct_id, session_id, run_id)
        self._land("early", "autocapture-only-session", message_ids["early"], event="$autocapture")
        flush_persons_and_events()
        return message_ids

    def _land(
        self,
        distinct_id: str,
        session_id: str,
        run_id: str | None,
        at: datetime = NOW - timedelta(minutes=5),
        event: str = "$pageview",
    ) -> None:
        query = f"?plan=pro&ph_workflow_run={run_id}" if run_id else "?plan=pro"
        _create_event(
            team=self.team,
            event=event,
            distinct_id=distinct_id,
            timestamp=at,
            properties={"$current_url": f"https://example.com/reset{query}", "$session_id": session_id},
        )

    def _impact(self, **params: str) -> dict:
        response = self.client.get(self._url("impact/"), {"workflow_id": self.workflow_id, **params})
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()

    def _impact_sessions(self, **params: str | None) -> dict:
        query = {"workflow_id": self.workflow_id, **params}
        response = self.client.get(
            self._url("impact_sessions/"), {key: value for key, value in query.items() if value is not None}
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()

    @parameterized.expand([("link tagging on", True, 2), ("link tagging off", False, None)])
    def test_impact_counts_how_far_this_workflows_sends_got(self, _flag, _name, link_tagging_enabled, sessions):
        self.team.workflows_config.email_workflow_run_link_tag_enabled = link_tagging_enabled
        self.team.workflows_config.save()
        self._seed_impact_sends()

        assert self._impact(date_from=(NOW - timedelta(days=29)).isoformat()) == {
            **IMPACT_COUNTS,
            "after_click": None,
            "without_click": None,
            "sessions": sessions,
            "link_tagging_enabled": link_tagging_enabled,
        }

    def test_counts_conversions_within_a_week_of_the_click_against_sends_nobody_clicked(self, _flag):
        self._seed_impact_sends()

        assert self._impact(event="purchase", date_from=(NOW - timedelta(days=29)).isoformat()) == {
            **IMPACT_COUNTS,
            "after_click": {"sends": 3, "converted": 2},
            "without_click": {"sends": 2, "converted": 2},
        }

    def test_keeps_the_funnel_and_conversions_when_the_session_count_fails(self, _flag):
        self._seed_impact_sends()
        timeout = wrap_clickhouse_query_error(ServerException("Timeout exceeded", code=159))

        def time_out_the_session_count(query, *args, **kwargs):
            if kwargs["query_type"] == "transactional_email_impact_sessions":
                raise timeout
            return execute_hogql_query(query, *args, **kwargs)

        with (
            patch(
                "products.messaging.backend.services.transactional_email_log.execute_hogql_query",
                side_effect=time_out_the_session_count,
            ),
            patch("products.messaging.backend.services.transactional_email_log.capture_exception") as reported,
        ):
            impact = self._impact(event="purchase", date_from=(NOW - timedelta(days=29)).isoformat())

        assert impact == {
            **IMPACT_COUNTS,
            "after_click": {"sends": 3, "converted": 2},
            "without_click": {"sends": 2, "converted": 2},
            "sessions": None,
        }
        reported.assert_called_once_with(timeout, {"workflow_id": str(self.workflow_id), "team_id": self.team.id})

    def test_counts_conversions_of_sends_whose_ids_overflow_the_teams_clickhouse_query_size(self, _flag):
        long_distinct_ids = [f"long-{index:02d}-{'€' * 380}" for index in range(LONG_ID_SENDS)]
        for minutes_ago, distinct_id in enumerate(long_distinct_ids, start=10):
            if minutes_ago % 2:
                create_person(team=self.team, distinct_ids=[distinct_id])
            message_id = self._send(minutes_ago, f"{distinct_id}@example.com", [("sent", 1, ""), ("delivered", 2, "")])
            sent_at = NOW - timedelta(minutes=minutes_ago)
            self._record_distinct_id(message_id, distinct_id, f"{distinct_id}@example.com", sent_at)
            _create_event(
                team=self.team, event="purchase", distinct_id=distinct_id, timestamp=sent_at + timedelta(hours=1)
            )
        flush_persons_and_events()

        with patch.dict(
            CLICKHOUSE_PER_TEAM_QUERY_SETTINGS, {str(self.team.id): {"max_query_size": SMALL_MAX_QUERY_SIZE}}
        ):
            impact = self._impact(event="purchase", date_from=(NOW - timedelta(days=1)).isoformat())

        assert impact["without_click"] == {"sends": LONG_ID_SENDS, "converted": LONG_ID_SENDS}

    def test_counts_a_session_once_when_its_sends_fall_in_two_query_batches(self, _flag):
        clicked = [("sent", 1, ""), ("delivered", 2, ""), ("clicked", 60, "")]
        message_ids = [
            self._send(minutes_ago, f"reader-{minutes_ago}@example.com", clicked)
            for minutes_ago in range(10, 10 + CLICKED_SENDS_PAST_ONE_BATCH)
        ]
        self._land("reader", "shared-session", message_ids[0])
        self._land("reader", "shared-session", message_ids[-1])
        self._land("reader", "first-batch-session", message_ids[0])
        self._land("reader", "second-batch-session", message_ids[-1])
        flush_persons_and_events()

        with patch.dict(
            CLICKHOUSE_PER_TEAM_QUERY_SETTINGS, {str(self.team.id): {"max_query_size": SMALL_MAX_QUERY_SIZE}}
        ):
            impact = self._impact(date_from=(NOW - timedelta(days=1)).isoformat())

        assert (impact["clicked"], impact["sessions"]) == (CLICKED_SENDS_PAST_ONE_BATCH, 3)

    @parameterized.expand([("past the limit", 1, 2, 1), ("at the limit", 2, 3, None)])
    def test_counts_sessions_of_the_newest_clicked_sends_with_ties_broken_by_message_id(
        self, _flag, _name, limit, sessions, capped_at
    ):
        clicked = [("sent", 1, ""), ("delivered", 2, ""), ("clicked", 60, "")]
        dropped = self._send(30, "first@example.com", clicked, message_id="11111111-1111-4111-8111-111111111111")
        kept = self._send(30, "second@example.com", clicked, message_id="22222222-2222-4222-8222-222222222222")
        self._land("first", "dropped-session", dropped)
        self._land("second", "kept-session", kept)
        self._land("second", "kept-second-session", kept)
        flush_persons_and_events()

        with patch("products.messaging.backend.services.transactional_email_log.MAX_RESULTS_RECIPIENTS", limit):
            impact = self._impact(date_from=(NOW - timedelta(days=1)).isoformat())

        assert (impact["sessions"], impact["sessions_capped_at"]) == (sessions, capped_at)

    @parameterized.expand(
        [
            ("every_session", {}, True, ["b-tied-session", "b-session", "a-session", "old-session"], False),
            ("link_tagging_off", {}, False, [], False),
            (
                "every_workflow",
                {"workflow_id": None},
                True,
                ["welcome-session", "b-tied-session", "b-session", "a-session", "old-session"],
                False,
            ),
            ("limit", {"limit": "2"}, True, ["b-tied-session", "b-session"], True),
        ]
    )
    def test_lists_the_sessions_from_this_emails_links_newest_first(
        self, _flag, _name, params, link_tagging_enabled, expected, expected_has_more
    ):
        self.team.workflows_config.email_workflow_run_link_tag_enabled = link_tagging_enabled
        self.team.workflows_config.save()
        clicked = [("sent", 1, ""), ("delivered", 2, ""), ("clicked", 60, "")]
        a = self._send(120, "a@example.com", clicked)
        b = self._send(90, "b@example.com", clicked)
        not_clicked = self._send(80, "c@example.com", [("sent", 1, ""), ("delivered", 2, "")])
        other_workflow = create_workflow_for_test(team_id=self.team.id, name="Welcome").id
        welcome = self._send(70, "d@example.com", clicked, workflow_id=other_workflow)
        self._land("a", "a-session", a, at=NOW - timedelta(minutes=50))
        self._land("a", "a-session", b, at=NOW - timedelta(minutes=10))
        self._land("b", "b-session", b, at=NOW - timedelta(minutes=20))
        self._land("b", "b-tied-session", b, at=NOW - timedelta(minutes=20))
        self._land("b", "old-session", b, at=NOW - timedelta(minutes=100))
        self._land("c", "not-clicked-session", not_clicked)
        self._land("d", "welcome-session", welcome)
        self._land("b", "untagged-session", None)
        flush_persons_and_events()

        listed = self._impact_sessions(date_from=(NOW - timedelta(days=1)).isoformat(), **params)

        first_pageviews = {
            "welcome-session": {
                "session_id": "welcome-session",
                "message_id": welcome,
                "workflow_id": str(other_workflow),
                "first_pageview_at": _wire_timestamp(NOW - timedelta(minutes=5)),
            },
            "a-session": {
                "session_id": "a-session",
                "message_id": a,
                "workflow_id": str(self.workflow_id),
                "first_pageview_at": _wire_timestamp(NOW - timedelta(minutes=50)),
            },
            "b-session": {
                "session_id": "b-session",
                "message_id": b,
                "workflow_id": str(self.workflow_id),
                "first_pageview_at": _wire_timestamp(NOW - timedelta(minutes=20)),
            },
            "b-tied-session": {
                "session_id": "b-tied-session",
                "message_id": b,
                "workflow_id": str(self.workflow_id),
                "first_pageview_at": _wire_timestamp(NOW - timedelta(minutes=20)),
            },
            "old-session": {
                "session_id": "old-session",
                "message_id": b,
                "workflow_id": str(self.workflow_id),
                "first_pageview_at": _wire_timestamp(NOW - timedelta(minutes=100)),
            },
        }
        assert listed == {
            "sessions": [first_pageviews[session] for session in expected],
            "has_more": expected_has_more,
            "link_tagging_enabled": link_tagging_enabled,
        }

    def test_breaks_ties_in_the_query_before_the_session_cap(self, _flag):
        clicked = [("sent", 1, ""), ("delivered", 2, ""), ("clicked", 60, "")]
        sends = sorted(self._send(30, f"tied-{n}@example.com", clicked) for n in range(TIED_SENDS))
        for run_id in reversed(sends):
            self._land("tied", "tied-sends-session", run_id, at=NOW - timedelta(minutes=10))
        tied_sessions = [f"tied-session-{n:03d}" for n in range(202)]
        for session_id in tied_sessions:
            self._land("tied", session_id, sends[-1], at=NOW - timedelta(minutes=20))
        flush_persons_and_events()

        listed = self._impact_sessions(date_from=(NOW - timedelta(days=1)).isoformat())

        assert (len(listed["sessions"]), listed["has_more"]) == (200, True)
        assert listed["sessions"][0] == {
            "session_id": "tied-sends-session",
            "message_id": sends[0],
            "workflow_id": str(self.workflow_id),
            "first_pageview_at": _wire_timestamp(NOW - timedelta(minutes=10)),
        }
        assert [session["session_id"] for session in listed["sessions"][1:]] == sorted(tied_sessions, reverse=True)[
            :199
        ]

    def test_leaves_out_later_landings_before_the_session_cap(self, _flag):
        clicked = [("sent", 1, ""), ("delivered", 2, ""), ("clicked", 60, "")]
        message_id = self._send(120, "reader@example.com", clicked)
        self._land("reader", "earlier-session", message_id, at=NOW - timedelta(minutes=100))
        for n in range(201):
            self._land("reader", f"later-session-{n:03d}", message_id, at=NOW - timedelta(minutes=10))
        flush_persons_and_events()

        listed = self._impact_sessions(
            date_from=(NOW - timedelta(days=1)).isoformat(),
            landed_before=(NOW - timedelta(hours=1)).isoformat(),
        )

        assert listed == {
            "sessions": [
                {
                    "session_id": "earlier-session",
                    "message_id": message_id,
                    "workflow_id": str(self.workflow_id),
                    "first_pageview_at": _wire_timestamp(NOW - timedelta(minutes=100)),
                }
            ],
            "has_more": False,
            "link_tagging_enabled": True,
        }

    @parameterized.expand(
        [
            ("send_stamped_after_its_landing", 1000, -1000),
            ("sub_second_stamps", -200, -100),
            ("send_at_the_end_of_the_pad", 5 * 60 * 1000 - 200, -100),
        ]
    )
    def test_keeps_a_landing_just_before_the_cutoff(self, _flag, _name, send_offset_ms, landing_offset_ms):
        cutoff = NOW - timedelta(hours=2) + timedelta(milliseconds=300)
        clicked = [("sent", 1, ""), ("delivered", 2, ""), ("clicked", 60, "")]
        message_id = self._send(0, "edge@example.com", clicked, at=cutoff + timedelta(milliseconds=send_offset_ms))
        self._land("edge", "edge-session", message_id, at=cutoff + timedelta(milliseconds=landing_offset_ms))
        self._land("at-cutoff", "at-cutoff-session", message_id, at=cutoff)
        flush_persons_and_events()

        listed = self._impact_sessions(
            date_from=(NOW - timedelta(days=1)).isoformat(), landed_before=cutoff.isoformat()
        )

        assert [session["session_id"] for session in listed["sessions"]] == ["edge-session"]

    def test_lists_sessions_for_a_cutoff_at_the_end_of_time(self, _flag):
        clicked = [("sent", 1, ""), ("delivered", 2, ""), ("clicked", 60, "")]
        message_id = self._send(30, "late@example.com", clicked)
        self._land("late", "late-session", message_id, at=NOW - timedelta(minutes=20))
        flush_persons_and_events()

        listed = self._impact_sessions(
            date_from=(NOW - timedelta(days=1)).isoformat(), landed_before="9999-12-31T23:59:00Z"
        )

        assert [session["session_id"] for session in listed["sessions"]] == ["late-session"]

    def test_lists_no_sessions_for_a_cutoff_at_the_start_of_time(self, _flag):
        clicked = [("sent", 1, ""), ("delivered", 2, ""), ("clicked", 60, "")]
        message_id = self._send(30, "early@example.com", clicked)
        self._land("early", "early-session", message_id, at=NOW - timedelta(minutes=20))
        flush_persons_and_events()

        with self.capture_select_queries() as queries:
            listed = self._impact_sessions(
                date_from=(NOW - timedelta(days=1)).isoformat(), landed_before="0001-01-01T00:00:00Z"
            )

        assert listed == {"sessions": [], "has_more": False, "link_tagging_enabled": True}
        assert queries == []

    def test_finds_an_older_landing_behind_a_full_cap_of_recent_sends(self, _flag):
        clicked = [("sent", 1, ""), ("delivered", 2, ""), ("clicked", 60, "")]
        older_send = self._send(120, "reader@example.com", clicked)
        self._land("reader", "older-session", older_send, at=NOW - timedelta(minutes=100))
        self._clicked_sends(MAX_RESULTS_RECIPIENTS, minutes_ago=30)
        flush_persons_and_events()

        listed = self._impact_sessions(
            date_from=(NOW - timedelta(days=1)).isoformat(),
            landed_before=(NOW - timedelta(hours=1)).isoformat(),
        )

        assert listed == {
            "sessions": [
                {
                    "session_id": "older-session",
                    "message_id": older_send,
                    "workflow_id": str(self.workflow_id),
                    "first_pageview_at": _wire_timestamp(NOW - timedelta(minutes=100)),
                }
            ],
            "has_more": False,
            "link_tagging_enabled": True,
        }

    def test_lists_only_the_sessions_of_the_sends_in_the_first_query(self, _flag):
        clicked = [("sent", 1, ""), ("delivered", 2, ""), ("clicked", 60, "")]
        message_ids = [
            self._send(minutes_ago, f"reader-{minutes_ago}@example.com", clicked)
            for minutes_ago in range(10, 10 + CLICKED_SENDS_PAST_ONE_BATCH)
        ]
        newest_send, oldest_send = message_ids[0], message_ids[-1]
        self._land("reader", "newest-send-session", newest_send, at=NOW - timedelta(minutes=30))
        self._land("reader", "oldest-send-session", oldest_send, at=NOW - timedelta(minutes=20))
        flush_persons_and_events()

        with patch.dict(
            CLICKHOUSE_PER_TEAM_QUERY_SETTINGS, {str(self.team.id): {"max_query_size": SMALL_MAX_QUERY_SIZE}}
        ):
            listed = self._impact_sessions(date_from=(NOW - timedelta(days=1)).isoformat())

        assert listed == {
            "sessions": [
                {
                    "session_id": "newest-send-session",
                    "message_id": newest_send,
                    "workflow_id": str(self.workflow_id),
                    "first_pageview_at": _wire_timestamp(NOW - timedelta(minutes=30)),
                }
            ],
            "has_more": True,
            "link_tagging_enabled": True,
        }

    def test_reads_the_newest_10000_clicked_sends(self, _flag):
        queued = [NOW - timedelta(minutes=10, seconds=n) for n in range(SENDS_PAST_THE_CAP)]
        message_ids = [str(UUIDT(unix_time_ms=int(at.timestamp() * 1000))) for at in queued]
        sync_execute(
            f"""
            INSERT INTO {EMAIL_STATUS_EVENTS_DATA_TABLE}
                (team_id, message_id, status, version, created_at, status_at, recipient, function_id,
                 _timestamp, _offset, _partition)
            VALUES
            """,
            [
                {
                    "team_id": self.team.id,
                    "message_id": message_id,
                    "status": row_status,
                    "version": RANK[row_status] * 2**48 + int(at.timestamp() * 1000) + seconds * 1000,
                    "created_at": at,
                    "status_at": at + timedelta(seconds=seconds),
                    "recipient": f"capped-{n}@example.com" if row_status == "queued" else "",
                    "function_id": self.workflow_id if row_status == "queued" else "",
                    "_timestamp": at,
                    "_offset": 0,
                    "_partition": 0,
                }
                for n, (message_id, at) in enumerate(zip(message_ids, queued, strict=True))
                for row_status, seconds in (("queued", 0), ("clicked", 60))
            ],
        )
        last_send_read, first_send_left_out = message_ids[9_999], message_ids[10_000]
        self._land("reader", "last-send-read-session", last_send_read, at=NOW - timedelta(minutes=20))
        self._land("reader", "send-left-out-session", first_send_left_out, at=NOW - timedelta(minutes=15))
        flush_persons_and_events()

        # Every send the cap lets through fits one query, so only the cap can leave a send out.
        with patch.dict(
            CLICKHOUSE_PER_TEAM_QUERY_SETTINGS,
            {str(self.team.id): {"max_query_size": QUERY_SIZE_FOR_EVERY_CAPPED_SEND}},
        ):
            listed = self._impact_sessions(date_from=(NOW - timedelta(days=1)).isoformat())

        assert listed == {
            "sessions": [
                {
                    "session_id": "last-send-read-session",
                    "message_id": last_send_read,
                    "workflow_id": str(self.workflow_id),
                    "first_pageview_at": _wire_timestamp(NOW - timedelta(minutes=20)),
                }
            ],
            "has_more": True,
            "link_tagging_enabled": True,
        }

    def test_has_no_session_count_or_cap_when_a_batch_fills_the_row_limit(self, _flag):
        clicked = [("sent", 1, ""), ("delivered", 2, ""), ("clicked", 60, "")]
        for reader in ("first", "second"):
            message_id = self._send(30, f"{reader}@example.com", clicked)
            self._land(reader, f"{reader}-session", message_id)
            self._land(reader, f"{reader}-other-session", message_id)
        flush_persons_and_events()

        with (
            patch("products.messaging.backend.services.transactional_email_log.MAX_RESULTS_RECIPIENTS", 1),
            patch("products.messaging.backend.services.transactional_email_log.MAX_SELECT_RETURNED_ROWS", 1),
        ):
            impact = self._impact(date_from=(NOW - timedelta(days=1)).isoformat())

        assert (impact["clicked"], impact["sessions"], impact["sessions_capped_at"]) == (2, None, None)

    def test_sizes_impact_batches_by_the_default_limit_when_a_team_turns_the_limit_off(self, _flag):
        welcomed: list[str] = []
        with patch.dict(CLICKHOUSE_PER_TEAM_QUERY_SETTINGS, {str(self.team.id): {"max_query_size": 0}}):
            few = len(self._impact_query_types_after_adding_sends(welcomed, 3))
            more = len(self._impact_query_types_after_adding_sends(welcomed, 3))

        assert few > 0
        assert more == few

    def test_counts_each_send_to_one_distinct_id_that_a_single_conversion_follows(self, _flag):
        create_person(team=self.team, distinct_ids=["repeat"])
        for minutes_ago in (180, 120):
            message_id = self._send(minutes_ago, "repeat@example.com", [("sent", 1, ""), ("delivered", 2, "")])
            self._record_distinct_id(message_id, "repeat", "repeat@example.com", NOW - timedelta(minutes=minutes_ago))
        _create_event(team=self.team, event="purchase", distinct_id="repeat", timestamp=NOW - timedelta(minutes=60))
        flush_persons_and_events()

        impact = self._impact(event="purchase", date_from=(NOW - timedelta(days=1)).isoformat())

        assert impact["without_click"] == {"sends": 2, "converted": 2}

    def test_labels_the_message_asset_lookup_impact_runs_in_clickhouses_query_log(self, _flag):
        self._impact_query_types_after_adding_sends([], 1)

        rows = sync_execute(
            """
            SELECT DISTINCT JSONExtractString(log_comment, 'query_type') FROM system.query_log
            WHERE type = 'QueryFinish' AND event_date >= yesterday() AND current_database = currentDatabase()
              AND JSONExtractInt(log_comment, 'team_id') = %(team_id)s
              AND arrayExists(table -> endsWith(table, '.message_assets'), tables)
            """,
            {"team_id": self.team.id},
        )
        assert rows == [("message_assets_for_invocations",)]

    def _impact_query_types_after_adding_sends(self, welcomed: list[str], count: int) -> list[str]:
        for _ in range(count):
            name = f"welcome-{len(welcomed)}"
            welcomed.append(name)
            create_person(team=self.team, distinct_ids=[name])
            message_id = self._send(60, f"{name}@example.com", [("sent", 1, ""), ("delivered", 2, "")])
            self._record_distinct_id(message_id, name, f"{name}@example.com", NOW - timedelta(minutes=60))
            _create_event(team=self.team, event="purchase", distinct_id=name, timestamp=NOW - timedelta(minutes=30))
        flush_persons_and_events()
        [(since_micros,)] = sync_execute("SELECT toUnixTimestamp64Micro(now64(6))")

        impact = self._impact(event="purchase", date_from=(NOW - timedelta(days=1)).isoformat())

        assert impact["without_click"] == {"sends": len(welcomed), "converted": len(welcomed)}
        sync_execute("SYSTEM FLUSH LOGS")
        rows = sync_execute(
            """
            SELECT any(JSONExtractString(log_comment, 'query_type')) FROM system.query_log
            WHERE event_time_microseconds >= fromUnixTimestamp64Micro(%(since_micros)s) AND current_database = currentDatabase()
              AND position(query, %(impact_request)s) > 0
            GROUP BY query_id
            """,
            {
                "since_micros": since_micros,
                "impact_request": f"request:_api_projects_{self.team.id}_transactional_email_log_impact_",
            },
        )
        return [query_type for (query_type,) in rows]

    def test_impact_follows_a_click_and_its_conversion_past_the_end_of_the_period(self, _flag):
        slow_id = self._seed_impact_sends()["slow"]
        slow_sent_at = NOW - timedelta(minutes=SLOW_SEND_MINUTES_AGO)
        period_end = slow_sent_at + timedelta(days=1)
        self._land("slow", "in-the-period", slow_id, at=slow_sent_at + timedelta(hours=2))
        self._land("slow", "in-the-week-after", slow_id, at=period_end + timedelta(days=6))
        self._land("slow", "past-the-week-after", slow_id, at=period_end + timedelta(days=8))
        flush_persons_and_events()

        assert self._impact(
            event="purchase",
            date_from=(slow_sent_at - timedelta(hours=1)).isoformat(),
            date_to=period_end.isoformat(),
        ) == {
            "sent": 1,
            "delivered": 1,
            "opened": 1,
            "clicked": 1,
            "not_clicked": 0,
            "untracked": 0,
            "clicks_untracked": 0,
            "window_days": 7,
            "after_click": {"sends": 1, "converted": 1},
            "without_click": {"sends": 0, "converted": 0},
            "sessions": 2,
            "sessions_capped_at": None,
            "link_tagging_enabled": True,
        }

    def test_counts_a_send_with_tracking_off_in_the_period_it_was_queued_in(self, _flag):
        self._send(3 * 24 * 60, "queued-before@example.com", [("sent", 2 * 86400, "untracked")])
        self._send(24 * 60, "queued-inside@example.com", [("sent", 1, "untracked")])
        self._send(13 * 60, "sent-after-the-period@example.com", [("sent", 2 * 3600, "untracked")])
        self._send(14 * 60, "also-sent-after-the-period@example.com", [("sent", 3 * 3600, "untracked")])

        impact = self._impact(
            date_from=(NOW - timedelta(days=2)).isoformat(), date_to=(NOW - timedelta(hours=12)).isoformat()
        )

        assert (impact["sent"], impact["untracked"]) == (3, 3)

    def test_hides_the_sends_of_a_workflow_the_user_cannot_view(self, _flag):
        restricted = create_workflow_for_test(team_id=self.team.id, name="Payroll").id
        visible_id = self._send(20, "jane@example.com", [("sent", 1, ""), ("clicked", 60, "")])
        hidden_id = self._send(10, "boss@example.com", [("sent", 1, ""), ("clicked", 60, "")], workflow_id=restricted)
        self._land("jane", "jane-session", visible_id)
        self._land("boss", "boss-session", hidden_id)
        flush_persons_and_events()
        deleted_workflow = create_workflow_for_test(team_id=self.team.id, name="Old").id
        deleted_id = self._send(
            5, "old@example.com", [("sent", 1, "")], workflow_id=deleted_workflow, domain="old.example.com"
        )
        destroy_workflow(team_id=self.team.id, hog_flow_id=UUID(deleted_workflow))
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        create_access_control(
            team_id=self.team.id,
            resource="hog_flow",
            resource_id=restricted,
            access_level="none",
            organization_member_id=self.organization_membership.id,
        )

        owned = create_workflow_for_test(team_id=self.team.id, name="Owned", created_by_id=self.user.id).id
        owned_id = self._send(3, "owned@example.com", [("sent", 1, "")], workflow_id=owned)
        create_access_control(
            team_id=self.team.id,
            resource="hog_flow",
            resource_id=owned,
            access_level="none",
            organization_member_id=self.organization_membership.id,
        )

        denied_then_deleted = create_workflow_for_test(team_id=self.team.id, name="Secret").id
        denied_then_deleted_id = self._send(
            2, "secret@example.com", [("sent", 1, "")], workflow_id=denied_then_deleted, domain="secret.example.com"
        )
        create_access_control(
            team_id=self.team.id,
            resource="hog_flow",
            resource_id=denied_then_deleted,
            access_level="none",
            organization_member_id=self.organization_membership.id,
        )
        destroy_workflow(team_id=self.team.id, hog_flow_id=UUID(denied_then_deleted))

        listed = self.client.get(self._url()).json()["results"]
        detail = self.client.get(self._url(f"{hidden_id}/"))
        activity = self.client.get(self._url(f"{hidden_id}/activity/"))
        results = self.client.get(self._url("results/"), {"workflow_id": restricted, "event": "purchase"})
        impact = self.client.get(self._url("impact/"), {"workflow_id": restricted})
        impact_sessions = self.client.get(self._url("impact_sessions/"), {"workflow_id": restricted})
        every_workflow_sessions = self._impact_sessions(workflow_id=None)["sessions"]

        stats = self.client.get(self._url("stats/"), {"group_by": "sending_domain"}).json()["results"]
        over_time = self.client.get(self._url("stats_over_time/")).json()["buckets"]

        assert [r["message_id"] for r in listed] == [owned_id, deleted_id, visible_id]
        assert sum(bucket["counts"]["sent"] for bucket in over_time) == 3
        assert detail.status_code == status.HTTP_404_NOT_FOUND
        assert activity.status_code == status.HTTP_404_NOT_FOUND
        assert results.status_code == status.HTTP_404_NOT_FOUND
        assert impact.status_code == status.HTTP_404_NOT_FOUND
        assert impact_sessions.status_code == status.HTTP_404_NOT_FOUND
        assert [session["session_id"] for session in every_workflow_sessions] == ["jane-session"]
        assert {row["label"] for row in stats} == {"mail.example.com", "old.example.com"}
        assert self.client.get(self._url(f"{deleted_id}/")).json()["recipient"] == "old@example.com"
        assert self.client.get(self._url(f"{denied_then_deleted_id}/")).status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand([("person", ["", "{id}/", "{id}/activity/"]), ("query", ["{id}/activity/"])])
    def test_recipients_need_access_to_persons_and_their_activity_to_queries(self, _flag, resource, denied):
        message_id = self._send(10, "jane@example.com", [("sent", 1, "")])
        self._deny_member(resource)
        paths = ["", "{id}/", "{id}/activity/", "stats/"]

        responses = {path: self.client.get(self._url(path.format(id=message_id))).status_code for path in paths}

        assert responses == {path: 403 if path in denied else 200 for path in paths}

    @parameterized.expand(
        [
            ("impact/", {"workflows-email-impact"}, 404),
            ("impact_sessions/", {"workflows-email-impact", "email-messaging-home"}, 404),
            ("impact_sessions/", {"workflows-email-impact"}, 200),
        ]
    )
    def test_impact_answers_only_teams_with_its_flags(self, flag, path, flags_off, expected):
        flag.side_effect = lambda key, *args, **kwargs: key not in flags_off

        response = self.client.get(self._url(path), {"workflow_id": self.workflow_id})

        assert response.status_code == expected

    def test_email_status_events_queries_stay_on_legacy_cluster(self, _flag):
        from unittest.mock import patch

        from posthog.schema import HogQLQueryModifiers

        from posthog.models.event.new_events_schema import events_route_scope, get_events_route, use_new_events_schema

        seen: list[tuple[bool | None, bool]] = []

        def fake_execute(*args, **kwargs):
            modifiers = get_events_route()
            seen.append(
                (modifiers.useNewEventsSchema if modifiers is not None else None, use_new_events_schema(self.team.id))
            )
            return []

        with (
            events_route_scope(HogQLQueryModifiers(useNewEventsSchema=True)),
            patch("products.messaging.backend.services.transactional_email_log.sync_execute", side_effect=fake_execute),
        ):
            response = self.client.get(self._url(""))

        assert response.status_code == status.HTTP_200_OK
        assert seen and all(pair == (False, False) for pair in seen)

    def test_impact_sessions_allows_user_targeted_messaging_home_flag(self, flag):
        flag.side_effect = lambda key, distinct_id, *args, **kwargs: (
            key == "email-messaging-home" and distinct_id == self.user.distinct_id
        )

        response = self.client.get(self._url("impact_sessions/"), {"workflow_id": self.workflow_id})

        assert response.status_code == status.HTTP_200_OK

    def test_counts_conversions_only_with_query_access(self, _flag):
        clicked_id = self._send(30, "jane@example.com", [("sent", 1, ""), ("delivered", 2, ""), ("clicked", 60, "")])
        self._land("jane", "jane-session", clicked_id)
        flush_persons_and_events()
        self._deny_member("query")

        funnel = self.client.get(self._url("impact/"), {"workflow_id": self.workflow_id})
        conversions = self.client.get(self._url("impact/"), {"workflow_id": self.workflow_id, "event": "purchase"})
        results = self.client.get(self._url("results/"), {"workflow_id": self.workflow_id, "event": "purchase"})
        sessions = self.client.get(self._url("impact_sessions/"), {"workflow_id": self.workflow_id})

        assert funnel.status_code == status.HTTP_200_OK, funnel.json()
        assert (funnel.json()["clicked"], funnel.json()["sessions"], funnel.json()["link_tagging_enabled"]) == (
            1,
            None,
            True,
        )
        assert conversions.status_code == status.HTTP_403_FORBIDDEN, conversions.json()
        assert results.status_code == status.HTTP_403_FORBIDDEN, results.json()
        assert sessions.status_code == status.HTTP_403_FORBIDDEN, sessions.json()

    def test_impact_reads_the_default_link_tag_setting_without_saving_workflow_settings(self, _flag):
        TeamWorkflowsConfig.objects.filter(team_id=self.team.id).delete()

        impact = self._impact()

        assert impact["link_tagging_enabled"] is True
        assert not TeamWorkflowsConfig.objects.filter(team_id=self.team.id).exists()

    def test_counts_no_sessions_when_nobody_clicked(self, _flag):
        self._send(30, "jane@example.com", [("sent", 1, ""), ("delivered", 2, "")])

        impact = self._impact(date_from=(NOW - timedelta(days=1)).isoformat())

        assert (impact["delivered"], impact["clicked"], impact["sessions"]) == (1, 0, 0)

    def test_names_a_send_from_code_by_its_template_key_and_links_its_code_email(self, _flag):
        workflow_id = str(create_code_email_workflow(team_id=self.team.id, key="order-shipped"))
        code_email = TransactionalEmailKey.objects.for_team(self.team.id, canonical=True).create(
            team_id=self.team.id, key="order-shipped", hog_flow_id=workflow_id
        )
        taken_workflow_id = str(create_code_email_workflow(team_id=self.team.id, key="welcome"))
        TransactionalEmailKey.objects.for_team(self.team.id, canonical=True).create(
            team_id=self.team.id, key="welcome", hog_flow_id=taken_workflow_id
        )
        MessageTemplate.objects.create(team=self.team, name="Welcome", key="welcome")
        message_id = self._send(5, "jane@example.com", [("sent", 1, "")], workflow_id=workflow_id)
        self._send(10, "john@example.com", [("sent", 1, "")])
        self._send(15, "joe@example.com", [("sent", 1, "")], workflow_id=taken_workflow_id)

        listed = self.client.get(self._url()).json()["results"]
        detail = self.client.get(self._url(f"{message_id}/")).json()
        stats = self.client.get(self._url("stats/"), {"group_by": "template"}).json()["results"]

        assert [(r["template_name"], r["code_email_id"]) for r in listed] == [
            ("order-shipped", str(code_email.id)),
            ("Password reset", None),
            ("welcome", None),
        ]
        assert (detail["code_email_id"], detail["sensitive"]) == (str(code_email.id), False)
        assert sorted((r["label"], r["template_id"], r["code_email_id"]) for r in stats) == [
            ("Password reset", str(self.template.id), None),
            ("order-shipped", None, str(code_email.id)),
            ("welcome", None, None),
        ]

    def test_no_access_to_workflows_also_hides_the_sends_of_deleted_ones(self, _flag):
        deleted_workflow = create_workflow_for_test(team_id=self.team.id, name="Old").id
        deleted_id = self._send(5, "old@example.com", [("sent", 1, "")], workflow_id=deleted_workflow)
        destroy_workflow(team_id=self.team.id, hog_flow_id=UUID(deleted_workflow))
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        create_access_control(
            team_id=self.team.id,
            resource="hog_flow",
            access_level="none",
            organization_member_id=self.organization_membership.id,
        )
        assert self.client.get(self._url()).status_code == status.HTTP_403_FORBIDDEN

        granted_id = self._send(10, "jane@example.com", [("sent", 1, "")])
        create_access_control(
            team_id=self.team.id,
            resource="hog_flow",
            resource_id=str(self.workflow_id),
            access_level="viewer",
            organization_member_id=self.organization_membership.id,
        )

        listed = self.client.get(self._url())
        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert [r["message_id"] for r in listed.json()["results"]] == [granted_id]
        assert self.client.get(self._url(f"{deleted_id}/")).status_code == status.HTTP_404_NOT_FOUND


class TestStatsBuckets(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "keeps_the_repeated_hour_when_clocks_go_back",
                datetime(2026, 10, 25, 0, 10, tzinfo=UTC),
                datetime(2026, 10, 25, 2, 0, tzinfo=UTC),
                EmailStatsInterval.HOUR,
                [(10, 25, 0), (10, 25, 1)],
            ),
            (
                "starts_each_day_on_local_midnight_across_a_clock_change",
                datetime(2026, 10, 24, 12, 0, tzinfo=UTC),
                datetime(2026, 10, 26, 12, 0, tzinfo=UTC),
                EmailStatsInterval.DAY,
                [(10, 23, 22), (10, 24, 22), (10, 25, 23)],
            ),
        ]
    )
    def test_bucket_starts(self, _name, start, end, interval, expected):
        starts = _bucket_starts(start, end, interval, ZoneInfo("Europe/Prague"))

        assert [(moment.month, moment.day, moment.hour) for moment in starts] == expected
