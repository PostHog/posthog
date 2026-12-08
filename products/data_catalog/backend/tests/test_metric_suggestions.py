import json
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import override_settings

from asgiref.sync import async_to_sync, sync_to_async
from parameterized import parameterized

from posthog.models import Organization, Team, User
from posthog.models.oauth import OAuthApplication
from posthog.temporal.oauth import SIGNALS_APP_CLIENT_ID_DEV

from products.data_catalog.backend.facade.contracts import AgentSource
from products.data_catalog.backend.logic import metric_suggestions, usage_uncovered
from products.data_catalog.backend.logic.agent_query_log import AgentRun
from products.data_catalog.backend.logic.measure_fingerprint import extract_measures
from products.data_catalog.backend.logic.metric_suggestions import (
    DraftsUnavailable,
    SuggestionRun,
    suggest_metrics_for_team,
    suggested_metrics,
)
from products.data_catalog.backend.logic.usage_adjusted import AgentQuery
from products.data_catalog.backend.logic.usage_snapshots import UsageWindow
from products.data_catalog.backend.logic.usage_uncovered import DRAFT_MODEL, HumanShape
from products.data_catalog.backend.models import MetricSuggestion

REVENUE = "SELECT sum(properties.amount) FROM events WHERE event = 'purchase' AND properties.paid = true"
ERRORS = "SELECT count() FROM events WHERE event = '$exception' AND properties.level = 'fatal'"
DURATION = "SELECT avg(properties.duration) FROM events WHERE event = 'session_ended' AND properties.plan = 'pro'"
END = datetime(2026, 10, 20, tzinfo=UTC)
WINDOW = UsageWindow(start=END - timedelta(days=28), end=END)

_DRAFTS: dict[str, dict[str, Any]] = {
    "purchase": {"keep": True, "name": "paidRevenue", "definition": REVENUE, "merge_key": "paid revenue"},
    "$exception": {"keep": False},
    "session_ended": {"keep": True, "name": "proSessionLength", "definition": DURATION, "merge_key": "pro length"},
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


def _on_test_thread(function: Any, thread_sensitive: bool = False) -> Any:
    # The test's transaction is visible only on the test thread's database connection.
    return sync_to_async(function, thread_sensitive=True)


_REMOTE_CONFIG = "products.data_catalog.backend.logic.proposed_metrics_gate.posthoganalytics.get_remote_config_payload"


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
            patch.object(metric_suggestions, "database_sync_to_async", _on_test_thread),
            patch.object(usage_uncovered, "database_sync_to_async", _on_test_thread),
            patch.object(usage_uncovered, "fetch_human_shape_pages", read("human_shapes", iter([shapes]))),
            patch.object(usage_uncovered, "fetch_shape_sources", read("shape_sources", [])),
            patch.object(metric_suggestions, "fetch_agent_runs", read("agent_runs", agent_runs)),
            patch.object(metric_suggestions, "build_async_anthropic_client", opened),
            override_settings(CLOUD_DEPLOYMENT="US"),
            patch(_REMOTE_CONFIG, side_effect=lambda _key: {"organization_ids": list(self.listed)}),
        ):
            yield

    def _run(
        self,
        drafter: _Drafter,
        shapes: list[HumanShape],
        agent_runs: list[AgentRun] | None = None,
        during: Mapping[str, Callable[[], None]] | None = None,
    ) -> SuggestionRun:
        with self._week(drafter, shapes, agent_runs or [], during):
            return async_to_sync(suggest_metrics_for_team)(team_id=self.team.id, window=WINDOW, heartbeat=lambda: None)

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
        assert [[proposal.name for proposal in proposals] for proposals in lists] == [
            ["paidRevenue"],
            ["paidRevenue", "proSessionLength"],
            ["proSessionLength"],
        ]
        assert lists[0][0].agents == AgentSource(people=1, sessions=1, runs=3)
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
            kept = suggested_metrics(self.team.id)
            partial = self._run(_Drafter(failing=frozenset({"$exception"})), [*shapes, self._shape(3, DURATION)])

        assert [proposal.name for proposal in stored] == ["paidRevenue"]
        assert kept == stored
        assert (partial.draft_failures, [proposal.name for proposal in suggested_metrics(self.team.id)]) == (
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
