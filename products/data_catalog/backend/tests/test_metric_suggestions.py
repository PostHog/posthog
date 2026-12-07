import json
import dataclasses
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from posthog.test.base import APIBaseTest, BaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from asgiref.sync import async_to_sync, sync_to_async
from parameterized import parameterized
from rest_framework import status
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.schema import HogQLQueryResponse

from posthog.hogql.errors import QueryError

from posthog.constants import AvailableFeature
from posthog.exceptions import ClickHouseAtCapacity, ClickHouseQueryTimeOut
from posthog.models import Organization, Team, User
from posthog.models.oauth import OAuthApplication
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.temporal.oauth import SIGNALS_APP_CLIENT_ID_DEV

from products.access_control.backend.facade.testing import create_access_control
from products.dashboards.backend.models.dashboard import Dashboard
from products.data_catalog.backend.facade.contracts import AgentSource, ChartSource, ProposedMetric
from products.data_catalog.backend.logic import definition_check, metric_suggestions, usage_uncovered
from products.data_catalog.backend.logic.agent_query_log import AgentRun
from products.data_catalog.backend.logic.definition_check import CheckOutcome, DefinitionCheck
from products.data_catalog.backend.logic.measure_fingerprint import extract_measures
from products.data_catalog.backend.logic.metric_suggestions import (
    DraftsUnavailable,
    RunHolder,
    StoredSample,
    SuggestionRun,
    checked_drafts,
    delete_expired_suggestions,
    store_suggestions,
    suggest_metrics_for_team,
    suggested_metrics,
)
from products.data_catalog.backend.logic.usage_adjusted import AgentQuery
from products.data_catalog.backend.logic.usage_snapshots import UsageWindow
from products.data_catalog.backend.logic.usage_uncovered import DRAFT_MODEL, HumanShape, ProposalDraft
from products.data_catalog.backend.models import MetricSuggestion
from products.data_catalog.backend.temporal.proposed_metrics.types import ProposedMetricsInput
from products.data_catalog.backend.tests.threads import on_test_thread
from products.product_analytics.backend.facade.models import Insight

_WEEKLY_RUN = RunHolder(step="weekly-run", attempt=1)
REVENUE = "SELECT sum(properties.amount) FROM events WHERE event = 'purchase' AND properties.paid = true"
ERRORS = "SELECT count() FROM events WHERE event = '$exception' AND properties.level = 'fatal'"
DURATION = "SELECT avg(properties.duration) FROM events WHERE event = 'session_ended' AND properties.plan = 'pro'"
# Not a real key. The personal API key prefix and enough letters and digits make the format.
API_KEY = "phx_FakeKeyForTests0123456789"
WEBHOOK = f"SELECT count() FROM events WHERE event = 'webhook_sent' AND properties.header = '{API_KEY}'"
EXPORTS = "SELECT count() FROM events WHERE event = 'export' AND properties.format = 'csv'"
END = datetime(2026, 10, 20, tzinfo=UTC)
WINDOW = UsageWindow(start=END - timedelta(days=28), end=END)

_DRAFTS: dict[str, dict[str, Any]] = {
    "purchase": {"keep": True, "name": "paidRevenue", "definition": REVENUE, "merge_key": "paid revenue"},
    "$exception": {"keep": False},
    "session_ended": {"keep": True, "name": "proSessionLength", "definition": DURATION, "merge_key": "pro length"},
    "webhook_sent": {
        "keep": True,
        "name": "webhooksSent",
        "definition": "SELECT count() FROM events WHERE event = 'webhook_sent'",
        "merge_key": "webhooks",
    },
    "export": {"keep": True, "name": "csvExports", "definition": EXPORTS, "merge_key": "csv exports"},
}


class _Drafter:
    """A gateway client that drafts from a fixed reply per measure, and keeps each prompt it got.

    A call for a measure in ``failing`` raises, as a gateway that serves no model does. ``on_call`` runs at each
    call, before the reply.
    """

    def __init__(self, failing: frozenset[str] = frozenset(), on_call: Callable[[], None] | None = None) -> None:
        self.prompts: list[str] = []
        self.failing = failing
        self.on_call = on_call
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs: Any) -> SimpleNamespace:
        prompt = kwargs["messages"][-1]["content"]
        self.prompts.append(prompt)
        if self.on_call is not None:
            # The call runs on the event loop, and only the test thread's connection sees the test's transaction.
            await sync_to_async(self.on_call, thread_sensitive=True)()
        if any(marker in prompt for marker in self.failing):
            raise RuntimeError("The gateway serves no model.")
        reply = next(reply for marker, reply in _DRAFTS.items() if marker in prompt)
        content = json.dumps({"description": "d", **reply})
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=content)])


_REMOTE_CONFIG = "products.data_catalog.backend.logic.proposed_metrics_gate.posthoganalytics.get_remote_config_payload"


def _clickhouse(failures: Mapping[str, Exception] | None = None) -> Callable[..., HogQLQueryResponse]:
    """The ClickHouse run of a definition check. A definition that holds a key of ``failures`` raises its error."""

    def run(**kwargs: Any) -> HogQLQueryResponse:
        hogql = kwargs["query"].to_hogql()
        for marker, error in (failures or {}).items():
            if marker in hogql:
                raise error
        return HogQLQueryResponse(results=[])

    return run


class TestCheckedDrafts(SimpleTestCase):
    def test_a_draft_without_a_definition_is_stored_as_noise(self) -> None:
        drafts = {
            "unparsed": ProposalDraft(name="paidRevenue", description="d", definition="", merge_key="revenue"),
            "valid": ProposalDraft(name="csvExports", description="d", definition="SELECT 1", merge_key="exports"),
        }

        kept = checked_drafts(drafts, {"valid": DefinitionCheck(outcome=CheckOutcome.PASSED)})

        assert kept == {"unparsed": None, "valid": drafts["valid"]}


class TestSuggestMetricsForTeam(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.colleague = User.objects.create_and_join(self.organization, "colleague@example.com", "password")
        self.reads: list[tuple[str, dict[str, Any]]] = []
        self.listed = [str(self.organization.id)]

    def _shape(self, query_hash: int, sql: str) -> HumanShape:
        return HumanShape(
            query_hash=query_hash, sample_sql=sql, user_ids=frozenset({self.user.id, self.colleague.id}), writes=2
        )

    @contextmanager
    def _week(
        self,
        drafter: _Drafter,
        shapes: list[HumanShape],
        agent_runs: list[AgentRun],
        during: Mapping[str, Callable[[], None]] | None = None,
        clickhouse: Callable[..., HogQLQueryResponse] | None = None,
    ) -> Iterator[None]:
        @asynccontextmanager
        async def opened(**_: Any) -> AsyncIterator[_Drafter]:
            yield drafter

        def read(name: str, rows: Any) -> Any:
            def fetch(**kwargs: Any) -> Any:
                self.reads.append((name, kwargs))
                # The agent read and the shape source read run on a worker thread, so a hook for them may write to
                # the database there. The human shape read runs on the event loop.
                if during and name in during:
                    during[name]()
                return rows

            return fetch

        with (
            patch.object(metric_suggestions, "database_sync_to_async", on_test_thread),
            patch.object(usage_uncovered, "database_sync_to_async", on_test_thread),
            patch.object(usage_uncovered, "fetch_human_shape_pages", read("human_shapes", iter([shapes]))),
            patch.object(usage_uncovered, "fetch_shape_sources", read("shape_sources", [])),
            patch.object(metric_suggestions, "fetch_agent_runs", read("agent_runs", agent_runs)),
            patch.object(metric_suggestions, "build_async_anthropic_client", opened),
            override_settings(CLOUD_DEPLOYMENT="US"),
            patch(_REMOTE_CONFIG, side_effect=lambda _key: {"organization_ids": list(self.listed)}),
            patch.object(definition_check, "database_sync_to_async", on_test_thread),
            patch.object(definition_check, "execute_hogql_query", clickhouse or _clickhouse()),
        ):
            yield

    def _run(
        self,
        drafter: _Drafter,
        shapes: list[HumanShape],
        agent_runs: list[AgentRun] | None = None,
        during: Mapping[str, Callable[[], None]] | None = None,
        holder: RunHolder = _WEEKLY_RUN,
        clickhouse: Callable[..., HogQLQueryResponse] | None = None,
    ) -> SuggestionRun:
        with self._week(drafter, shapes, agent_runs or [], during, clickhouse):
            return async_to_sync(suggest_metrics_for_team)(
                team_id=self.team.id, window=WINDOW, heartbeat=lambda: None, holder=holder, manual=False
            )

    def test_a_later_run_drafts_only_new_measures_and_replaces_the_list(self) -> None:
        # A draft from an earlier model is drafted again.
        MetricSuggestion.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            fingerprint_digest=extract_measures(ERRORS)[0].digest,
            name="old_draft",
            draft_model="an-earlier-model",
        )
        agent = AgentQuery(
            occurred_at=END - timedelta(days=1),
            trace_id="session-1",
            distinct_id=str(self.user.distinct_id),
            intent="",
            sql=REVENUE,
            is_scout=False,
        )
        weeks = [
            [self._shape(1, REVENUE), self._shape(2, ERRORS)],
            [self._shape(1, REVENUE), self._shape(2, ERRORS), self._shape(3, DURATION)],
            [self._shape(3, DURATION)],
        ]
        # The last week holds no agent run, so the revenue measure has no use in it and leaves the list.
        agent_weeks = [[AgentRun(query=agent, runs=3)], [AgentRun(query=agent, runs=3)], []]
        drafters = [_Drafter() for _ in weeks]
        lists = []

        for drafter, shapes, agent_runs in zip(drafters, weeks, agent_weeks, strict=True):
            self._run(drafter, shapes, agent_runs)
            lists.append(suggested_metrics(self.team.id))

        assert [len(drafter.prompts) for drafter in drafters] == [2, 1, 0]
        assert [[suggestion.proposal.name for suggestion in suggestions] for suggestions in lists] == [
            ["paidRevenue"],
            ["paidRevenue", "proSessionLength"],
            ["proSessionLength"],
        ]
        assert lists[0][0].proposal.agents == AgentSource(people=1, sessions=1, runs=3)
        assert sorted(MetricSuggestion.objects.for_team(self.team.id).values_list("name", "noise", "draft_model")) == [
            ("", True, DRAFT_MODEL),
            ("paidRevenue", False, DRAFT_MODEL),
            ("proSessionLength", False, DRAFT_MODEL),
        ]

    def test_an_organization_without_ai_consent_gets_no_queries_or_drafts(self) -> None:
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()
        drafter = _Drafter()

        self._run(drafter, [self._shape(1, REVENUE), self._shape(2, DURATION)])

        assert self.reads == []
        assert drafter.prompts == []
        assert not MetricSuggestion.objects.for_team(self.team.id).exists()

    def test_a_project_run_reads_each_environment_and_leaves_scout_runs_out(self) -> None:
        environment = Team.objects.create(organization=self.organization, name="Staging", parent_team=self.team)
        OAuthApplication.objects.create(
            client_id=SIGNALS_APP_CLIENT_ID_DEV,
            name="Invented scout app",
            redirect_uris="http://localhost/cb",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            algorithm="RS256",
            organization=self.organization,
        )

        self._run(_Drafter(), [self._shape(1, REVENUE), self._shape(2, DURATION)])

        assert {name: kwargs["team_ids"] for name, kwargs in self.reads} == {
            "human_shapes": (self.team.id, environment.id),
            "agent_runs": (self.team.id, environment.id),
            "shape_sources": (self.team.id, environment.id),
        }
        [agent_read] = [kwargs for name, kwargs in self.reads if name == "agent_runs"]
        assert agent_read["excluded_client_names"] == frozenset({"Invented scout app"})

    def test_a_new_draft_model_keeps_the_stored_list_when_every_draft_fails_and_counts_a_partial_failure(
        self,
    ) -> None:
        shapes = [self._shape(1, REVENUE), self._shape(2, ERRORS)]
        self._run(_Drafter(), shapes)
        stored = suggested_metrics(self.team.id)

        with patch.object(metric_suggestions, "DRAFT_MODEL", "an-invented-newer-model"):
            with self.assertRaises(DraftsUnavailable):
                self._run(_Drafter(failing=frozenset({"purchase", "$exception"})), shapes)
            with self.assertRaises(DraftsUnavailable):
                self._run(_Drafter(), shapes[:1], clickhouse=_clickhouse({"purchase": ClickHouseAtCapacity()}))
            kept = suggested_metrics(self.team.id)
            partial = self._run(_Drafter(failing=frozenset({"$exception"})), [*shapes, self._shape(3, DURATION)])

        assert [suggestion.proposal.name for suggestion in stored] == ["paidRevenue"]
        assert kept == stored
        assert (partial.draft_failures, [item.proposal.name for item in suggested_metrics(self.team.id)]) == (
            1,
            ["paidRevenue", "proSessionLength"],
        )

    @parameterized.expand(
        [
            ("during_the_fold", "agent_runs", frozenset(), 0, False),
            # No draft call succeeds, and the run still skips instead of raising DraftsUnavailable.
            ("during_drafts_that_fail", "draft", frozenset({"purchase", "session_ended"}), 1, False),
            ("before_the_write", "shape_sources", frozenset(), 2, False),
            ("leaves_the_compute_list_during_the_fold", "agent_runs", frozenset(), 0, True),
            ("leaves_the_compute_list_before_the_write", "shape_sources", frozenset(), 2, True),
        ]
    )
    def test_consent_withdrawn_mid_run_stops_the_model_calls_and_writes_nothing(
        self, _name: str, moment: str, failing: frozenset[str], expected_prompts: int, unlisted: bool
    ) -> None:
        def withdraw_consent() -> None:
            if unlisted:
                self.listed.clear()
            else:
                Organization.objects.filter(id=self.organization.id).update(is_ai_data_processing_approved=False)

        drafter = _Drafter(failing=failing, on_call=withdraw_consent if moment == "draft" else None)
        # One draft at a time, so the second draft starts only after the first call withdrew consent.
        with patch.object(usage_uncovered, "_DRAFT_CONCURRENCY", 1):
            result = self._run(
                drafter, [self._shape(1, REVENUE), self._shape(2, DURATION)], during={moment: withdraw_consent}
            )

        assert result == SuggestionRun(skipped=True)
        assert len(drafter.prompts) == expected_prompts
        assert not MetricSuggestion.objects.for_team(self.team.id).exists()

    def test_consent_withdrawn_during_the_last_draft_call_starts_no_definition_check(self) -> None:
        def withdraw_consent() -> None:
            Organization.objects.filter(id=self.organization.id).update(is_ai_data_processing_approved=False)

        checked: list[dict[str, Any]] = []

        def clickhouse(**kwargs: Any) -> HogQLQueryResponse:
            checked.append(kwargs)
            return HogQLQueryResponse(results=[])

        result = self._run(_Drafter(on_call=withdraw_consent), [self._shape(1, REVENUE)], clickhouse=clickhouse)

        assert (result, len(checked)) == (SuggestionRun(skipped=True), 0)
        assert not MetricSuggestion.objects.for_team(self.team.id).exists()

    @parameterized.expand(
        [
            ("another_run_skips_the_project", RunHolder(step="manual-run", attempt=1), False, True),
            ("a_retry_of_the_holding_step_takes_it_over", RunHolder(step="weekly-run", attempt=2), True, False),
        ]
    )
    def test_a_run_skips_a_project_while_another_run_holds_it(
        self, _name: str, second_holder: RunHolder, first_skipped: bool, second_skipped: bool
    ) -> None:
        started = False
        second: list[SuggestionRun] = []

        def start_second_run() -> None:
            # A second run that is not skipped reads the agent SQL too, so only the first read starts it.
            nonlocal started
            if started:
                return
            started = True
            second.append(
                async_to_sync(suggest_metrics_for_team)(
                    team_id=self.team.id, window=WINDOW, heartbeat=lambda: None, holder=second_holder, manual=False
                )
            )

        first = self._run(_Drafter(), [self._shape(1, REVENUE)], during={"agent_runs": start_second_run})
        next_week = self._run(_Drafter(), [self._shape(1, REVENUE)], holder=RunHolder(step="next-week-run", attempt=1))

        assert (first.skipped, second[0].skipped, next_week.skipped) == (first_skipped, second_skipped, False)

    def test_a_refresh_while_the_weekly_run_holds_the_project_starts_nothing_and_keeps_no_cooldown(self) -> None:
        self.client.force_login(self.user)
        url = f"/api/projects/{self.team.id}/data_catalog/metric_suggestions/refresh/"
        temporal = MagicMock(start_workflow=AsyncMock())
        statuses: list[int] = []

        def refresh() -> None:
            statuses.append(self.client.post(url).status_code)

        with (
            patch(_UI_FLAG, return_value=True),
            _compute_list({"organization_ids": [str(self.organization.id)]}),
            patch(f"{_SUGGESTIONS}.sync_connect", return_value=temporal),
        ):
            self._run(_Drafter(), [self._shape(1, REVENUE)], during={"agent_runs": refresh})
            refresh()

        assert statuses == [status.HTTP_409_CONFLICT, status.HTTP_202_ACCEPTED]
        assert temporal.start_workflow.await_count == 1

    def test_an_attempt_whose_retry_took_over_writes_nothing_and_leaves_the_reservation_to_the_retry(self) -> None:
        retry = RunHolder(step="weekly-run", attempt=2)
        # A nested run through the public path would release before the first attempt ends, so the retry reserves
        # directly and holds the project until the test ends.
        self.addCleanup(metric_suggestions._release_run, self.team.id, retry)

        def retry_takes_over() -> None:
            # A retry after a heartbeat timeout reserves the project while the first attempt still runs.
            metric_suggestions._reserve_run(self.team.id, retry)

        first = self._run(_Drafter(), [self._shape(1, REVENUE)], during={"agent_runs": retry_takes_over})
        manual = self._run(_Drafter(), [self._shape(1, REVENUE)], holder=RunHolder(step="manual-run", attempt=1))

        assert (first.skipped, manual.skipped, suggested_metrics(self.team.id)) == (True, True, [])

    def test_a_manual_run_that_finds_the_project_held_frees_the_refresh_hour(self) -> None:
        self.client.force_login(self.user)
        url = f"/api/projects/{self.team.id}/data_catalog/metric_suggestions/refresh/"
        temporal = MagicMock(start_workflow=AsyncMock())
        statuses: list[int] = []
        manual: list[SuggestionRun] = []

        def manual_run_meets_the_weekly_run() -> None:
            manual.append(
                async_to_sync(suggest_metrics_for_team)(
                    team_id=self.team.id,
                    window=WINDOW,
                    heartbeat=lambda: None,
                    holder=RunHolder(step="manual-run", attempt=1),
                    manual=True,
                )
            )

        with (
            patch(_UI_FLAG, return_value=True),
            _compute_list({"organization_ids": [str(self.organization.id)]}),
            patch(f"{_SUGGESTIONS}.sync_connect", return_value=temporal),
        ):
            statuses.append(self.client.post(url).status_code)
            self._run(_Drafter(), [self._shape(1, REVENUE)], during={"agent_runs": manual_run_meets_the_weekly_run})
            statuses.append(self.client.post(url).status_code)

        assert (statuses, manual[0].skipped) == ([status.HTTP_202_ACCEPTED, status.HTTP_202_ACCEPTED], True)

    def test_a_known_credential_reaches_neither_the_prompt_nor_the_stored_row(self) -> None:
        drafter = _Drafter()

        self._run(drafter, [self._shape(1, WEBHOOK)])

        [row] = MetricSuggestion.objects.for_team(self.team.id).values()
        [prompt] = drafter.prompts
        assert (API_KEY in prompt, API_KEY in json.dumps(row, default=str)) == (False, False)
        assert "properties.header = '[redacted]'" in prompt

    def test_a_query_that_loses_a_table_to_the_redaction_gets_no_draft(self) -> None:
        marker = "-----BEGIN " + "PRIVATE KEY-----"
        hidden_join = (
            f"SELECT sum(properties.amount) FROM events /* {marker} */ "
            "JOIN persons ON persons.id = events.person_id /* ' */ WHERE event = 'purchase'"
        )
        drafter = _Drafter()

        self._run(drafter, [self._shape(1, hidden_join), self._shape(3, DURATION)])

        assert len(drafter.prompts) == 1
        assert [item.proposal.name for item in suggested_metrics(self.team.id)] == ["proSessionLength"]

    @parameterized.expand(
        [
            ("marker_in_the_definition", {"definition": WEBHOOK.replace(API_KEY, "[redacted]")}, False),
            ("credential_in_the_merge_key", {"merge_key": f"webhooks sent with {API_KEY}"}, False),
            # The parse joins the words of a name, which would hide the key's prefix from the check.
            ("credential_in_the_name", {"name": f"webhooks_{API_KEY}"}, False),
            # The first run stores the draft unchecked, as a run did before the credential's format joined the list.
            ("credential_in_a_stored_draft", {"merge_key": f"webhooks sent with {API_KEY}"}, True),
        ]
    )
    def test_a_draft_that_holds_a_credential_or_its_marker_is_stored_as_noise(
        self, _name: str, reply: dict[str, str], stored_unchecked: bool
    ) -> None:
        shapes = [self._shape(1, WEBHOOK), self._shape(3, DURATION)]
        with patch.dict(_DRAFTS, {"webhook_sent": {**_DRAFTS["webhook_sent"], **reply}}):
            if stored_unchecked:
                with patch.object(metric_suggestions, "_without_credentials", dict):
                    self._run(_Drafter(), shapes)
            self._run(_Drafter(), shapes)

        assert [item.proposal.name for item in suggested_metrics(self.team.id)] == ["proSessionLength"]
        assert sorted(MetricSuggestion.objects.for_team(self.team.id).values_list("name", "noise")) == [
            ("", True),
            ("proSessionLength", False),
        ]

    def test_a_stored_draft_that_the_expiry_deletes_during_a_run_stays_hidden_until_a_new_draft(self) -> None:
        self._run(_Drafter(), [self._shape(3, DURATION)])

        def expire() -> None:
            MetricSuggestion.objects.for_team(self.team.id).delete()

        racing, next_run = _Drafter(), _Drafter()
        self._run(racing, [self._shape(3, DURATION)], during={"shape_sources": expire})
        listed_after_the_race = [item.proposal.name for item in suggested_metrics(self.team.id)]
        self._run(next_run, [self._shape(3, DURATION)])

        assert (len(racing.prompts), listed_after_the_race, len(next_run.prompts)) == (0, [], 1)
        assert [item.proposal.name for item in suggested_metrics(self.team.id)] == ["proSessionLength"]

    def test_a_run_drafts_again_a_measure_whose_stored_draft_expired(self) -> None:
        self._run(_Drafter(), [self._shape(3, DURATION)])
        MetricSuggestion.objects.for_team(self.team.id).update(renewed_at=END - timedelta(days=40))
        next_run = _Drafter()

        self._run(next_run, [self._shape(3, DURATION)])

        assert (len(next_run.prompts), [item.proposal.name for item in suggested_metrics(self.team.id)]) == (
            1,
            ["proSessionLength"],
        )

    def test_a_failed_definition_is_stored_as_noise_a_slow_one_is_kept_and_an_unchecked_one_is_drafted_again(
        self,
    ) -> None:
        shapes = [self._shape(1, REVENUE), self._shape(3, DURATION), self._shape(4, EXPORTS)]
        later = _Drafter()

        first = self._run(
            _Drafter(),
            shapes,
            clickhouse=_clickhouse(
                {
                    "purchase": QueryError("Unknown column."),
                    "session_ended": ClickHouseQueryTimeOut(),
                    "export": ClickHouseAtCapacity(),
                }
            ),
        )
        rows = sorted(
            MetricSuggestion.objects.for_team(self.team.id).values_list("fingerprint_digest", "name", "noise")
        )
        listed = [item.proposal.name for item in suggested_metrics(self.team.id)]
        second = self._run(later, shapes, clickhouse=_clickhouse({"purchase": QueryError("Unknown column.")}))

        assert (first.definition_failures, first.definitions_unchecked, first.definitions_slow, first.proposals) == (
            1,
            1,
            1,
            1,
        )
        assert rows == sorted(
            [
                (extract_measures(REVENUE)[0].digest, "", True),
                (extract_measures(DURATION)[0].digest, "proSessionLength", False),
            ]
        )
        assert listed == ["proSessionLength"]
        assert [prompt for prompt in later.prompts if "export" not in prompt] == []
        assert (second.definition_failures, second.definitions_unchecked, len(later.prompts)) == (0, 0, 1)
        assert sorted(item.proposal.name for item in suggested_metrics(self.team.id)) == [
            "csvExports",
            "proSessionLength",
        ]

    def test_the_cleanup_deletes_each_row_no_run_renewed_also_for_a_team_without_runs(self) -> None:
        self._run(_Drafter(), [self._shape(1, REVENUE), self._shape(2, ERRORS), self._shape(3, DURATION)])
        before_the_lifetime = END - timedelta(days=40)
        MetricSuggestion.objects.for_team(self.team.id).update(renewed_at=before_the_lifetime)
        assert suggested_metrics(self.team.id) == []
        other_team = Team.objects.create(organization=Organization.objects.create(name="Other org"), name="Other")
        MetricSuggestion.objects.for_team(other_team.id).create(
            team_id=other_team.id,
            fingerprint_digest="digest-other",
            draft_model=DRAFT_MODEL,
            renewed_at=before_the_lifetime,
        )

        self._run(_Drafter(), [self._shape(3, DURATION)])
        deleted = delete_expired_suggestions(END - timedelta(days=30))

        assert deleted == 3
        assert list(MetricSuggestion.objects.unscoped().values_list("team_id", "fingerprint_digest")) == [
            (self.team.id, extract_measures(DURATION)[0].digest)
        ]


_SUGGESTIONS = "products.data_catalog.backend.logic.metric_suggestions"
_UI_FLAG = f"{_SUGGESTIONS}.posthoganalytics.feature_enabled"


def _proposal(
    name: str,
    charts: list[ChartSource] | None = None,
    digests: list[str] | None = None,
    definition: str = "select count() from events",
) -> ProposedMetric:
    return ProposedMetric(
        name=name,
        description="d",
        definition=definition,
        measures=1,
        people=2,
        built=1,
        charts=charts or [],
        other_charts=0,
        surfaces=[],
        agents=None,
        fingerprint_digests=digests or [f"digest-{name}"],
    )


@contextmanager
def _compute_list(payload: object) -> Iterator[None]:
    # Only cloud defines the compute flag, so the list is empty anywhere else.
    with (
        override_settings(CLOUD_DEPLOYMENT="US"),
        patch(_REMOTE_CONFIG, return_value=payload),
    ):
        yield


class TestMetricSuggestionAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/data_catalog/metric_suggestions/"
        self.temporal = MagicMock()
        self.temporal.start_workflow = AsyncMock()

    def _store(self, *proposals: ProposedMetric, sample_sql: Mapping[str, str] | None = None) -> None:
        drafts = {
            proposal.fingerprint_digests[0]: ProposalDraft(
                name=proposal.name, description="d", definition=proposal.definition, merge_key=proposal.name
            )
            for proposal in proposals
        }
        samples = {
            digest: StoredSample(sql=(sample_sql or {}).get(digest, "select count() from events"), insight_ids=None)
            for digest in drafts
        }
        store_suggestions(self.team.id, drafts, list(proposals), samples, renewed=list(drafts))

    def _deny_query_access(self, resource: str = "query", team_id: int | None = None) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save(update_fields=["level"])
        create_access_control(
            team_id=team_id or self.team.id,
            resource=resource,
            access_level="none",
            organization_member_id=self.organization_membership.id,
        )
        cache.clear()

    def _flags(self, *, ui: bool = True, listed: bool = True, readable_list: bool = True) -> Any:
        payload = {"organization_ids": [str(self.organization.id)] if listed else []} if readable_list else None
        return (
            patch(_UI_FLAG, return_value=ui),
            _compute_list(payload),
            patch(f"{_SUGGESTIONS}.sync_connect", return_value=self.temporal),
        )

    def test_with_the_flag_off_the_list_says_so_and_the_refresh_refuses(self) -> None:
        self._store(_proposal("paidRevenue"))
        [suggestion] = suggested_metrics(self.team.id)
        ui_flag, compute_flags, temporal = self._flags(ui=False)

        with ui_flag, compute_flags, temporal:
            listed = self.client.get(self.url)
            refreshed = self.client.post(f"{self.url}refresh/")

        assert listed.json() == {"enabled": False, "query_access": False, "results": []}
        assert refreshed.status_code == status.HTTP_404_NOT_FOUND
        assert self.temporal.start_workflow.await_count == 0
        assert [item.id for item in suggested_metrics(self.team.id)] == [suggestion.id]

    @parameterized.expand(
        [
            ("no_denied_table", set(), {"event_count": ["chart001"], "paidRevenue": ["chart001"]}),
            # The draft of paidRevenue names no denied table, but the query of its measure reads one.
            ("a_denied_table", {"billing"}, {"event_count": ["chart001"]}),
        ]
    )
    @patch("products.data_catalog.backend.logic.usage_snapshots.Database.create_for")
    def test_the_list_shows_only_the_proposals_and_charts_the_reader_may_see(
        self, _name: str, denied: set[str], expected: dict[str, list[str]], create_database: MagicMock
    ) -> None:
        create_database.return_value = MagicMock(_denied_tables=denied, get_view_names=MagicMock(return_value=[]))
        Insight.objects.create(team=self.team, short_id="chart001", name="Revenue chart")
        charts = [
            ChartSource(
                insight_short_id=short_id, insight_name=short_id, dashboard_id=None, dashboard_name=None, people=2
            )
            for short_id in ("chart001", "deleted1")
        ]
        self._store(
            _proposal("paidRevenue", charts),
            _proposal("event_count", charts),
            sample_sql={"digest-paidRevenue": "select sum(amount) from billing"},
        )

        with patch(_UI_FLAG, return_value=True):
            response = self.client.get(self.url)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["enabled"] is True
        assert response["Cache-Control"] == "private, no-store"
        assert {
            variant["proposal"]["name"]: [chart["insight_short_id"] for chart in variant["proposal"]["charts"]]
            for entry in response.json()["results"]
            for variant in entry["variants"]
        } == expected

    def test_the_list_groups_the_definitions_of_one_name_and_puts_the_most_used_one_first(self) -> None:
        self._store(
            dataclasses.replace(_proposal("paid_revenue"), people=2, priority=5.0),
            dataclasses.replace(_proposal("trialStarts"), people=4, priority=4.0),
            dataclasses.replace(_proposal("paidRevenue"), people=9, priority=3.0),
        )

        with patch(_UI_FLAG, return_value=True):
            response = self.client.get(self.url)

        assert [
            (entry["name"], [variant["proposal"]["people"] for variant in entry["variants"]])
            for entry in response.json()["results"]
        ] == [("paidRevenue", [9, 2]), ("trialStarts", [4])]

    @parameterized.expand(
        [
            (
                "every_part_readable",
                ["a"],
                {"a": "select count() from events"},
                "select count() from events",
                True,
                None,
                True,
            ),
            ("an_empty_definition", ["a"], {"a": "select count() from events"}, "", True, None, True),
            (
                "a_later_measure_reads_a_denied_table",
                ["a", "b"],
                {"a": "select count() from events", "b": "select sum(amount) from billing"},
                "select count() from events",
                False,
                None,
                True,
            ),
            (
                "a_long_sample_that_reads_a_denied_table_at_its_end",
                ["a"],
                {"a": "select count() from events where " + "x = 1 and " * 300 + "id in (select id from billing)"},
                "select count() from events",
                False,
                None,
                True,
            ),
            ("a_measure_with_no_stored_row", ["a", "b"], {"a": "select count() from events"}, "", False, None, True),
            # The draft is reused, so it can still hold what the earlier query read.
            (
                "an_earlier_sample_read_a_denied_table",
                ["a"],
                {"a": "select count() from events"},
                "select count() from events",
                False,
                {"a": "select sum(amount) from billing"},
                True,
            ),
            (
                "an_earlier_sample_off_the_list_read_a_denied_table",
                ["a"],
                {"a": "select count() from events"},
                "select count() from events",
                False,
                {"a": "select sum(amount) from billing"},
                False,
            ),
        ]
    )
    @patch("products.data_catalog.backend.logic.usage_snapshots.Database.create_for")
    def test_a_reader_with_a_denied_table_sees_a_proposal_only_when_each_measure_is_readable(
        self,
        _name: str,
        digests: list[str],
        samples: dict[str, str],
        definition: str,
        shown: bool,
        earlier_samples: dict[str, str] | None,
        listed_earlier: bool,
        create_database: MagicMock,
    ) -> None:
        create_database.return_value = MagicMock(_denied_tables={"billing"}, get_view_names=MagicMock(return_value=[]))
        proposal = _proposal("paidRevenue", digests=digests, definition=definition)
        drafts = {
            digest: ProposalDraft(name="paidRevenue", description="d", definition=definition, merge_key="paid revenue")
            for digest in samples
        }
        if earlier_samples is not None:
            earlier = {digest: StoredSample(sql=sql, insight_ids=None) for digest, sql in earlier_samples.items()}
            store_suggestions(
                self.team.id, drafts, [proposal] if listed_earlier else [], earlier, renewed=list(earlier_samples)
            )
        current = {digest: StoredSample(sql=sql, insight_ids=None) for digest, sql in samples.items()}
        store_suggestions(self.team.id, drafts, [proposal], current, renewed=list(samples))

        with patch(_UI_FLAG, return_value=True):
            response = self.client.get(self.url)

        assert [entry["name"] for entry in response.json()["results"]] == (["paidRevenue"] if shown else [])

    @patch("products.data_catalog.backend.logic.usage_snapshots.Database.create_for")
    def test_a_reused_draft_off_the_list_keeps_the_tables_of_its_new_sample(self, create_database: MagicMock) -> None:
        create_database.return_value = MagicMock(_denied_tables={"billing"}, get_view_names=MagicMock(return_value=[]))
        proposal = _proposal("paidRevenue", digests=["a"], definition="select count() from events")
        draft = ProposalDraft(name="paidRevenue", description="d", definition=proposal.definition, merge_key="p")
        events = {"a": StoredSample(sql="select count() from events", insight_ids=None)}
        billing = {"a": StoredSample(sql="select sum(amount) from billing", insight_ids=None)}
        store_suggestions(self.team.id, {"a": draft}, [], events, renewed=["a"])
        store_suggestions(self.team.id, {"a": draft}, [], billing, renewed=["a"], reused=["a"])
        store_suggestions(self.team.id, {"a": draft}, [proposal], events, renewed=["a"], reused=["a"])

        with patch(_UI_FLAG, return_value=True):
            response = self.client.get(self.url)

        assert response.json()["results"] == []

    @parameterized.expand([("viewable", "none_for_another_member", True), ("private", "none", False)])
    def test_a_query_that_only_saved_insights_ran_shows_only_to_a_reader_who_can_open_one(
        self, _name: str, insight_rule: str, shown: bool
    ) -> None:
        insight = Insight.objects.create(team=self.team, short_id="private01", name="Private chart")
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save(update_fields=["level"])
        if insight_rule == "none":
            create_access_control(
                team_id=self.team.id,
                resource="insight",
                resource_id=str(insight.id),
                access_level="none",
                organization_member_id=self.organization_membership.id,
            )
        cache.clear()
        proposal = _proposal("paidRevenue")
        draft = ProposalDraft(name="paidRevenue", description="d", definition=proposal.definition, merge_key="p")
        sample = StoredSample(sql="select count() from events", insight_ids=frozenset({insight.id}))
        store_suggestions(
            self.team.id,
            {"digest-paidRevenue": draft},
            [proposal],
            {"digest-paidRevenue": sample},
            renewed=["digest-paidRevenue"],
        )

        with patch(_UI_FLAG, return_value=True):
            response = self.client.get(self.url)

        assert [entry["name"] for entry in response.json()["results"]] == (["paidRevenue"] if shown else [])

    @patch("products.data_catalog.backend.logic.usage_snapshots.Database.create_for")
    def test_a_table_denied_in_another_environment_of_the_project_hides_the_proposal(
        self, create_database: MagicMock
    ) -> None:
        environment = Team.objects.create(organization=self.organization, name="Staging", parent_team=self.team)

        def database(*, team: Team, **_: Any) -> MagicMock:
            denied = {"billing"} if team.id == environment.id else set()
            return MagicMock(_denied_tables=denied, get_view_names=MagicMock(return_value=[]))

        create_database.side_effect = database
        self._store(_proposal("paidRevenue"), sample_sql={"digest-paidRevenue": "select sum(amount) from billing"})

        with patch(_UI_FLAG, return_value=True):
            response = self.client.get(self.url)

        assert response.json()["results"] == []

    @patch("products.data_catalog.backend.logic.usage_snapshots.Database.create_for")
    def test_a_project_without_suggestions_lists_none_without_building_the_database(
        self, create_database: MagicMock
    ) -> None:
        with patch(_UI_FLAG, return_value=True):
            response = self.client.get(self.url)

        assert response.json() == {"enabled": True, "query_access": True, "results": []}
        create_database.assert_not_called()

    @parameterized.expand(
        [
            ("catalog_scope_only", [], status.HTTP_403_FORBIDDEN, None),
            ("catalog_and_query_scopes", ["query:read"], status.HTTP_200_OK, {"paidRevenue": []}),
            (
                "an_insight_scope",
                ["query:read", "insight:read"],
                status.HTTP_200_OK,
                {"paidRevenue": [("chart001", None)], "privateRevenue": []},
            ),
            (
                "insight_and_dashboard_scopes",
                ["query:read", "insight:read", "dashboard:read"],
                status.HTTP_200_OK,
                {"paidRevenue": [("chart001", "Board")], "privateRevenue": []},
            ),
        ]
    )
    def test_a_token_reads_the_list_and_its_charts_only_with_their_scopes(
        self,
        _name: str,
        scopes: list[str],
        expected_status: int,
        expected: dict[str, list[tuple[str, str | None]]] | None,
    ) -> None:
        insight = Insight.objects.create(team=self.team, short_id="chart001", name="Revenue chart")
        dashboard = Dashboard.objects.create(team=self.team, name="Board")
        chart = ChartSource(
            insight_short_id="chart001",
            insight_name="Revenue chart",
            dashboard_id=dashboard.id,
            dashboard_name="Board",
            people=2,
        )
        listed = _proposal("paidRevenue", [chart])
        private = _proposal("privateRevenue")
        draft = ProposalDraft(name="d", description="d", definition="select count() from events", merge_key="d")
        store_suggestions(
            self.team.id,
            dict.fromkeys(("digest-paidRevenue", "digest-privateRevenue"), draft),
            [listed, private],
            {
                "digest-paidRevenue": StoredSample(sql="select count() from events", insight_ids=None),
                "digest-privateRevenue": StoredSample(
                    sql="select count() from events", insight_ids=frozenset({insight.id})
                ),
            },
            renewed=["digest-paidRevenue", "digest-privateRevenue"],
        )
        raw_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="k", user=self.user, secure_value=hash_key_value(raw_key), scopes=["data_catalog:read", *scopes]
        )
        # Without the session, only the token can give access.
        self.client.logout()

        with patch(_UI_FLAG, return_value=True):
            response = self.client.get(self.url, HTTP_AUTHORIZATION=f"Bearer {raw_key}")

        assert response.status_code == expected_status, response.content
        if expected is not None:
            assert {
                variant["proposal"]["name"]: [
                    (listed_chart["insight_short_id"], listed_chart["dashboard_name"])
                    for listed_chart in variant["proposal"]["charts"]
                ]
                for entry in response.json()["results"]
                for variant in entry["variants"]
            } == expected

    @parameterized.expand(
        [
            ("no_ai_consent", False, True, False, True, status.HTTP_403_FORBIDDEN),
            ("not_in_the_rollout", True, False, False, True, status.HTTP_403_FORBIDDEN),
            ("no_query_access", True, True, True, True, status.HTTP_403_FORBIDDEN),
            ("an_unreadable_rollout_list", True, True, False, False, status.HTTP_503_SERVICE_UNAVAILABLE),
        ]
    )
    def test_refresh_refuses_an_ineligible_project_and_starts_nothing(
        self,
        _name: str,
        ai_approved: bool,
        listed: bool,
        query_denied: bool,
        readable_list: bool,
        expected_status: int,
    ) -> None:
        self.organization.is_ai_data_processing_approved = ai_approved
        if query_denied:
            self._deny_query_access()
        self.organization.save()
        ui_flag, compute_flags, temporal = self._flags(listed=listed, readable_list=readable_list)

        with ui_flag, compute_flags, temporal:
            response = self.client.post(f"{self.url}refresh/")

        assert response.status_code == expected_status, response.json()
        assert self.temporal.start_workflow.await_count == 0

    @parameterized.expand([("from_the_project", False), ("from_an_environment", True)])
    def test_refresh_starts_one_run_per_project_at_a_time(self, _name: str, from_environment: bool) -> None:
        team = (
            Team.objects.create(organization=self.organization, name="Staging", parent_team=self.team)
            if from_environment
            else self.team
        )
        url = f"/api/projects/{team.id}/data_catalog/metric_suggestions/refresh/"
        ui_flag, compute_flags, temporal = self._flags()

        with ui_flag, compute_flags, temporal:
            self.temporal.start_workflow.side_effect = WorkflowAlreadyStartedError(
                f"data-catalog-proposed-metrics-team-{self.team.id}", "data-catalog-proposed-metrics"
            )
            in_flight = self.client.post(url)
            self.temporal.start_workflow.side_effect = None
            # The refused start spent nothing, so it does not hold back this one.
            started = self.client.post(url)
            too_soon = self.client.post(url)

        assert (in_flight.status_code, started.status_code, too_soon.status_code) == (
            status.HTTP_409_CONFLICT,
            status.HTTP_202_ACCEPTED,
            status.HTTP_429_TOO_MANY_REQUESTS,
        )
        [_refused, accepted] = self.temporal.start_workflow.await_args_list
        assert accepted.args == ("data-catalog-proposed-metrics", ProposedMetricsInput(team_ids=[self.team.id]))
        assert accepted.kwargs["id"] == f"data-catalog-proposed-metrics-team-{self.team.id}"

    @parameterized.expand(
        [("no_catalog_access", "data_catalog"), ("no_query_access", "query"), ("a_key_for_the_environment_only", None)]
    )
    def test_a_refresh_from_an_environment_needs_access_in_the_main_environment(
        self, _name: str, resource: str | None
    ) -> None:
        environment = Team.objects.create(organization=self.organization, name="Staging", parent_team=self.team)
        headers: dict[str, Any] = {}
        if resource is None:
            raw_key = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="k",
                user=self.user,
                secure_value=hash_key_value(raw_key),
                scopes=["data_catalog:write", "query:read"],
                scoped_teams=[environment.id],
            )
            self.client.logout()
            headers = {"HTTP_AUTHORIZATION": f"Bearer {raw_key}"}
        else:
            self._deny_query_access(resource)
        ui_flag, compute_flags, temporal = self._flags()

        with ui_flag, compute_flags, temporal:
            response = self.client.post(
                f"/api/projects/{environment.id}/data_catalog/metric_suggestions/refresh/", **headers
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert self.temporal.start_workflow.await_count == 0

    @parameterized.expand([("in_the_project",), ("in_another_environment",), ("a_key_for_one_environment",)])
    def test_a_person_without_query_access_in_every_environment_sees_no_suggestions(self, case: str) -> None:
        environment = Team.objects.create(organization=self.organization, name="Staging", parent_team=self.team)
        self._store(_proposal("paidRevenue"))
        url = self.url
        headers: dict[str, Any] = {}
        if case == "in_the_project":
            self._deny_query_access()
        elif case == "in_another_environment":
            self._deny_query_access(team_id=environment.id)
        else:
            raw_key = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="k",
                user=self.user,
                secure_value=hash_key_value(raw_key),
                scopes=["data_catalog:read", "query:read"],
                scoped_teams=[environment.id],
            )
            self.client.logout()
            url, headers = (
                f"/api/projects/{environment.id}/data_catalog/metric_suggestions/",
                {"HTTP_AUTHORIZATION": f"Bearer {raw_key}"},
            )

        with patch(_UI_FLAG, return_value=True):
            listed = self.client.get(url, **headers)

        assert listed.json() == {"enabled": True, "query_access": False, "results": []}
