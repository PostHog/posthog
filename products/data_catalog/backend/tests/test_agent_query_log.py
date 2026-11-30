import json
from datetime import UTC, datetime, timedelta

from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import patch

from parameterized import parameterized

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.workload import Workload
from posthog.models import Organization, Team
from posthog.models.oauth import OAuthApplication
from posthog.temporal.oauth import SIGNALS_APP_CLIENT_ID_DEV

from products.data_catalog.backend.logic.agent_query_log import (
    AgentQueriesTruncated,
    AgentRun,
    fetch_agent_runs,
    scout_client_names,
)
from products.data_catalog.backend.logic.usage_proposed_metrics import ForeignTeamIds

# The archive table is not cleared between tests, so this test reads a day of its own.
AT = datetime(2026, 9, 14, 12, 0, tzinfo=UTC)
REVENUE = "SELECT sum(properties.amount) FROM events WHERE event = 'purchase'"
ERRORS = "SELECT count() FROM events WHERE event = '$exception'"
SCOUT_CLIENT = "Invented scout app"
# A generated query with a long list of literals, longer than the length limit of the reader.
LONG = "SELECT count() FROM events WHERE event IN (" + ", ".join(f"'event_{index}'" for index in range(8000)) + ")"


class TestFetchAgentRuns(ClickhouseTestMixin, BaseTest):
    def _insert(self, rows: list[dict]) -> None:
        sync_execute(
            """INSERT INTO sharded_query_log_archive_v3
            (initial_query_start_time, initial_query_id, event_time_microseconds, team_id, type, is_initial_query,
             lc_query__query, lc_user_id, lc_access_method, lc_is_impersonated, log_comment) VALUES""",
            [
                (
                    # The archive TTL reads this column, so it holds the real time. The reads filter on the event time.
                    datetime.now(UTC),
                    f"agent-{index}",
                    row.get("at", AT),
                    row.get("team_id", self.team.id),
                    row.get("type", "QueryFinish"),
                    1,
                    row["sql"],
                    row.get("user_id", self.user.id),
                    "oauth",
                    row.get("impersonated", False),
                    json.dumps({"source": row.get("source", "mcp"), **row.get("tags", {})}),
                )
                for index, row in enumerate(rows)
            ],
            workload=Workload.OFFLINE,
        )

    def test_keeps_finished_mcp_queries_of_the_project_and_counts_one_session_per_mcp_session(self) -> None:
        session = {"mcp_session_id": "session-1"}
        environment_id = Team.objects.create(organization=self.organization, name="Staging", parent_team=self.team).id
        self._insert(
            [
                {"sql": REVENUE, "tags": session},
                {"sql": REVENUE, "tags": session},
                {"sql": ERRORS, "tags": session},
                # Without a session id, each query is its own session.
                {"sql": ERRORS},
                {"sql": ERRORS},
                # A newer client sends only a conversation id. The session id wins when a client sends both.
                {"sql": ERRORS, "tags": {"mcp_conversation_id": "conversation-1"}},
                {"sql": ERRORS, "tags": {"mcp_conversation_id": "conversation-1"}},
                {"sql": REVENUE, "tags": {**session, "mcp_conversation_id": "conversation-2"}},
                {"sql": REVENUE, "tags": {**session, "mcp_oauth_client_name": "Invented coding agent"}},
                {"sql": ERRORS, "team_id": environment_id, "tags": {"mcp_session_id": "session-2"}},
                {"sql": REVENUE, "tags": {**session, "mcp_oauth_client_name": SCOUT_CLIENT}},
                {"sql": REVENUE, "source": "web", "tags": session},
                {"sql": REVENUE, "type": "ExceptionWhileProcessing", "tags": session},
                {"sql": REVENUE, "impersonated": True, "tags": session},
                {"sql": REVENUE, "tags": {**session, "is_scout_experiment": True}},
                {"sql": REVENUE, "user_id": 0, "tags": session},
                {"sql": REVENUE, "user_id": 987654, "tags": session},
                {"sql": REVENUE, "team_id": self.team.id + 1000, "tags": session},
                {"sql": REVENUE, "at": AT + timedelta(days=2), "tags": session},
                {"sql": LONG, "tags": session},
            ]
        )

        def read() -> list[AgentRun]:
            return fetch_agent_runs(
                team=self.team,
                window_start=AT - timedelta(days=1),
                window_end=AT + timedelta(days=1),
                excluded_client_names=[SCOUT_CLIENT],
                team_ids=(self.team.id, environment_id),
            )

        runs = read()
        with patch("products.data_catalog.backend.logic.agent_query_log.MAX_AGENT_ROWS", 3):
            with self.assertRaises(AgentQueriesTruncated):
                read()

        assert sorted((run.query.trace_id, run.query.sql, run.query.distinct_id, run.runs) for run in runs) == [
            ("conversation-1", ERRORS, self.user.distinct_id, 2),
            ("query-agent-3", ERRORS, self.user.distinct_id, 1),
            ("query-agent-4", ERRORS, self.user.distinct_id, 1),
            ("session-1", ERRORS, self.user.distinct_id, 1),
            ("session-1", REVENUE, self.user.distinct_id, 4),
            ("session-2", ERRORS, self.user.distinct_id, 1),
        ]


class TestAgentReadInputs(BaseTest):
    def test_a_team_id_outside_the_project_raises_before_the_query(self) -> None:
        other = Team.objects.create(organization=Organization.objects.create(name="Other"), name="Other")

        with self.assertRaises(ForeignTeamIds):
            fetch_agent_runs(
                team=self.team,
                window_start=AT - timedelta(days=1),
                window_end=AT + timedelta(days=1),
                excluded_client_names=[],
                team_ids=(self.team.id, other.id),
            )

    @parameterized.expand(
        [
            ("plain", f"{SCOUT_CLIENT}\n", "Invented earlier scout app", "Invented earlier scout app"),
            (
                "above_latin_1",
                f"{SCOUT_CLIENT} \U0001f680",
                "\u2728 Invented earlier caf\u00e9 app",
                "Invented earlier caf\u00e9 app",
            ),
        ]
    )
    def test_scout_names_hold_the_present_and_the_earlier_names_as_the_query_log_holds_them(
        self, _name: str, present: str, earlier: str, logged_earlier: str
    ) -> None:
        for client_id, name in ((SIGNALS_APP_CLIENT_ID_DEV, present), ("invented-client", "Invented agent")):
            OAuthApplication.objects.create(
                client_id=client_id,
                name=name,
                redirect_uris="http://localhost/cb",
                client_type=OAuthApplication.CLIENT_PUBLIC,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                algorithm="RS256",
                organization=self.organization,
            )

        with patch(
            "products.data_catalog.backend.logic.agent_query_log.EARLIER_SCOUT_CLIENT_NAMES",
            frozenset({earlier}),
        ):
            names = scout_client_names()

        assert names == {SCOUT_CLIENT, logged_earlier}
