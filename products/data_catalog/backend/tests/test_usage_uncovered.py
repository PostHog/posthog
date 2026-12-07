import json
import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import AsyncMock, patch

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.workload import Workload
from posthog.errors import InternalCHQueryError
from posthog.models import Organization, Team

from products.data_catalog.backend.facade.contracts import UncoveredGroup
from products.data_catalog.backend.facade.enums import MetricStatus, ShapeOutcome
from products.data_catalog.backend.logic import usage_uncovered
from products.data_catalog.backend.logic.measure_fingerprint import extract_measures
from products.data_catalog.backend.logic.metric_fingerprint import CatalogIndex, CatalogMeasure
from products.data_catalog.backend.logic.usage_adjusted import AgentQuery
from products.data_catalog.backend.logic.usage_proposed_metrics import (
    ForeignTeamIds,
    fetch_shape_sources,
    query_log_team_ids,
)
from products.data_catalog.backend.logic.usage_uncovered import (
    HUMAN_QUERY_FILTER,
    HUMAN_QUERY_PARAMETERS,
    DraftFailed,
    HumanShape,
    HumanShapesTruncated,
    MeasureFolder,
    ProposalDraft,
    _FoldedWindow,
    apply_drafts,
    camel_case_name,
    confirm_merges,
    draft_and_merge,
    draft_proposal,
    fetch_human_shape_pages,
    find_uncovered_into_snapshot,
    is_bare_measure,
    is_simple_measure,
    merge_candidates,
    parse_draft_reply,
)
from products.data_catalog.backend.models.metric import validate_metric_name

SIGNUPS = "SELECT count() FROM events WHERE event = 'signup'"
REVENUE = "SELECT sum(properties.amount) FROM events WHERE event = 'purchase' AND properties.paid = true"
ERRORS = "SELECT count() FROM events WHERE event = '$exception' AND properties.level = 'fatal'"
SIGNUPS_ID = UUID("00000000-0000-0000-0000-000000000001")
AT = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)

_MODULE = "products.data_catalog.backend.logic.usage_uncovered"


def _agent(sql: str, distinct_id: str, *, is_scout: bool = False, trace_id: str = "t") -> AgentQuery:
    return AgentQuery(occurred_at=AT, trace_id=trace_id, distinct_id=distinct_id, intent="", sql=sql, is_scout=is_scout)


def _index() -> CatalogIndex:
    return CatalogIndex(
        CatalogMeasure(metric_id=SIGNUPS_ID, status=MetricStatus.APPROVED, created_at=AT, fingerprint=fingerprint)
        for fingerprint in extract_measures(SIGNUPS)
    )


def _reply(text: str | None, stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(
        content=[] if text is None else [SimpleNamespace(type="text", text=text)], stop_reason=stop_reason
    )


def _client(create: Callable[..., Awaitable[SimpleNamespace]]) -> SimpleNamespace:
    return SimpleNamespace(messages=SimpleNamespace(create=create))


class _Gateway:
    def __init__(self, calls_with_consent: int, first_draft_reply: str = "", first_merge_reply: str = "") -> None:
        self.calls: list[str] = []
        self.calls_with_consent = calls_with_consent
        self.first_draft_reply = first_draft_reply
        self.first_merge_reply = first_merge_reply
        self.messages = SimpleNamespace(create=self._create)

    async def consent_holds(self) -> bool:
        return len(self.calls) < self.calls_with_consent

    async def _create(self, **request: Any) -> SimpleNamespace:
        if '"same"' in request["system"]:
            self.calls.append("merge check")
            if self.first_merge_reply and self.calls.count("merge check") == 1:
                return _reply(self.first_merge_reply)
            return _reply(json.dumps({"same": [["1", "2", "3"]]}))
        self.calls.append("draft")
        if self.first_draft_reply and len(self.calls) == 1:
            return _reply(self.first_draft_reply)
        return _reply(
            json.dumps(
                {"keep": True, "name": "revenue", "description": "d", "definition": "SELECT 1", "merge_key": "revenue"}
            )
        )


class TestMeasureFolder(SimpleTestCase):
    def test_people_union_across_surfaces_and_scouts_stay_out(self) -> None:
        folder = MeasureFolder()
        folder.add_human(
            HumanShape(
                query_hash=1,
                sample_sql=REVENUE,
                user_ids=frozenset({1}),
                writes=4,
            ),
            {1: "alice"},
        )
        folder.add_agent(_agent(REVENUE, "alice"))
        folder.add_agent(_agent(REVENUE, "bob"))
        folder.add_agent(_agent(REVENUE, "scout", is_scout=True))
        folder.add_agent(_agent(SIGNUPS, "alice"))
        folder.add_agent(_agent(SIGNUPS, "bob"))
        folder.add_agent(_agent(ERRORS, "scout", is_scout=True))
        folder.add_agent(_agent("SELECT uniq(person_id) FROM events", "alice"))

        groups = folder.groups(_index())

        assert [(group.outcome, group.distinct_people, group.built) for group in groups] == [
            (ShapeOutcome.UNCOVERED, 2, 5),
            (ShapeOutcome.COVERED, 2, 1),
        ]
        assert groups[1].matched_metric_id == SIGNUPS_ID

    def test_evidence_keeps_web_queries_and_agent_sessions_apart_from_scouts(self) -> None:
        folder = MeasureFolder()
        folder.add_human(
            HumanShape(query_hash=42, sample_sql=REVENUE, user_ids=frozenset({1}), writes=2),
            {1: "alice"},
        )
        folder.add_agent(_agent(REVENUE, "bob"))
        folder.add_agent(_agent(REVENUE, "scout", is_scout=True))

        evidence = folder.evidence(extract_measures(REVENUE)[0].digest)

        assert evidence.shape_hashes == frozenset({42})
        assert evidence.people == frozenset({"alice", "bob"})
        assert evidence.agent_people == frozenset({"bob"})
        assert evidence.agent_sessions == frozenset({"t"})
        assert evidence.agent_runs == 1

    @parameterized.expand(
        [
            ("only_saved_insights", frozenset({"insight-7", "insight-9"}), False, frozenset({7, 9})),
            ("an_insight_and_a_notebook", frozenset({"insight-7", "notebooks-3"}), False, frozenset({7})),
            ("only_a_notebook", frozenset({"notebooks-3"}), False, frozenset()),
            ("only_a_canvas", frozenset({"canvas-3"}), False, frozenset()),
            ("an_insight_and_a_dashboard", frozenset({"insight-7", "dashboard-4"}), False, frozenset({7})),
            ("no_saved_surface", frozenset(), False, None),
            ("an_agent_query_first", frozenset({"insight-7"}), True, None),
        ]
    )
    def test_a_sample_is_limited_to_insights_when_saved_surfaces_ran_it(
        self, _name: str, charts: frozenset[str], agent_first: bool, expected: frozenset[int] | None
    ) -> None:
        folder = MeasureFolder()
        if agent_first:
            folder.add_agent(_agent(REVENUE, "bob"))
        folder.add_human(
            HumanShape(query_hash=1, sample_sql=REVENUE, user_ids=frozenset(), writes=1, charts=charts), {}
        )

        assert folder.sample_insights(extract_measures(REVENUE)[0].digest) == expected


class TestBareMeasures(SimpleTestCase):
    @parameterized.expand(
        [
            ("count_of_a_table", "SELECT count() FROM events", True),
            ("count_star_is_the_same_measure", "SELECT count(*) FROM persons", True),
            ("unique_people", "SELECT uniq(person_id) FROM events", True),
            ("newest_row", "SELECT max(timestamp) FROM events", True),
            ("any_value", "SELECT any(key) FROM groups", True),
            ("dashboard_placeholder_only", "SELECT count() FROM events WHERE '{filters}'", True),
            ("team_scope_only", "SELECT count() FROM events WHERE team_id = 2", True),
            ("test_account_exclusion_only", "SELECT count() FROM persons WHERE email NOT ILIKE '%@example.com'", True),
            ("non_empty_check_only", "SELECT count() FROM orgs WHERE org_id != ''", True),
            ("single_event_count", "SELECT count() FROM events WHERE event = 'user signed up'", False),
            ("count_with_a_business_filter_on_email", "SELECT count() FROM orgs WHERE email_type = 'work'", False),
            ("placeholder_beside_an_event", "SELECT count() FROM events WHERE '{filters}' AND event = 'x'", False),
            ("conditional_count", "SELECT countIf(event = 'purchase') FROM events", False),
            ("sum_of_a_value", "SELECT sum(amount) FROM invoices", False),
            ("largest_value", "SELECT max(amount) FROM invoices", False),
            ("count_of_a_column", "SELECT count(paid_at_epoch) FROM invoices", False),
        ]
    )
    def test_is_bare_measure(self, _name: str, sql: str, expected: bool) -> None:
        assert is_bare_measure(extract_measures(sql)[0]) is expected

    @parameterized.expand(
        [
            ("single_event_count", "SELECT count() FROM events WHERE event = '$exception'", True),
            ("time_filter_is_ignored", "SELECT count() FROM events WHERE event = 'x' AND timestamp > now()", True),
            ("unique_people_on_one_event", "SELECT uniq(person_id) FROM events WHERE event = 'x'", True),
            ("list_of_events", "SELECT count() FROM events WHERE event IN ('a', 'b')", True),
            ("sum_of_one_property", "SELECT sum(properties.amount) FROM events WHERE event = 'x'", True),
            ("system_table", "SELECT count() FROM system.accounts WHERE status = 'active'", True),
            ("second_filter", "SELECT count() FROM events WHERE event = 'x' AND properties.plan = 'pro'", False),
            ("modeled_view", "SELECT round(sum(total_mrr)) FROM summary_month WHERE month >= today()", False),
            ("plain_sum_on_a_view", "SELECT sum(total_mrr) FROM summary_month", False),
            ("conditional_count", "SELECT countIf(properties.first = true) FROM events WHERE event = 'x'", False),
            ("calculation", "SELECT sum(toFloat(properties.cost)) FROM events WHERE event = 'x'", False),
            ("range_filter", "SELECT count() FROM events WHERE event = 'x' OR properties.a = 1", False),
            ("join", "SELECT count() FROM events e JOIN persons p ON e.person_id = p.id WHERE e.event = 'x'", False),
        ]
    )
    def test_is_simple_measure(self, _name: str, sql: str, expected: bool) -> None:
        assert is_simple_measure(extract_measures(sql)[0]) is expected

    def test_folder_drops_a_schema_lookup(self) -> None:
        lookup = "SELECT count(), uniq(table_name) FROM system.information_schema.columns WHERE description != ''"
        folder = MeasureFolder()
        for person in ("alice", "bob"):
            folder.add_agent(_agent(lookup, person))
            folder.add_human(
                HumanShape(query_hash=1, sample_sql=lookup, user_ids=frozenset({1}), writes=1),
                {1: person},
            )

        assert folder.groups(_index()) == []

    def test_folder_drops_a_simple_measure_unless_the_catalog_covers_it(self) -> None:
        folder = MeasureFolder()
        for person in ("alice", "bob"):
            folder.add_agent(_agent(SIGNUPS, person))
            folder.add_agent(_agent("SELECT count() FROM events WHERE event = 'other'", person))

        assert [group.outcome for group in folder.groups(_index())] == [ShapeOutcome.COVERED]

    def test_folder_drops_a_bare_measure_unless_the_catalog_covers_it(self) -> None:
        covered = "SELECT count() FROM persons"
        index = CatalogIndex(
            CatalogMeasure(metric_id=SIGNUPS_ID, status=MetricStatus.APPROVED, created_at=AT, fingerprint=fingerprint)
            for fingerprint in extract_measures(covered)
        )
        folder = MeasureFolder()
        for sql in ("SELECT count() FROM events", covered, REVENUE):
            folder.add_agent(_agent(sql, "alice"))
            folder.add_agent(_agent(sql, "bob"))
        folder.add_agent(_agent("SELECT max(timestamp) FROM events", "scout", is_scout=True))

        groups = folder.groups(index)

        assert {group.sample_sql: group.outcome for group in groups} == {
            covered: ShapeOutcome.COVERED,
            REVENUE: ShapeOutcome.UNCOVERED,
        }


class TestCamelCaseName(SimpleTestCase):
    @parameterized.expand(
        [
            ("snake_case", "user_signups", "userSignups"),
            ("spaces_and_capitals", "User Signups", "userSignups"),
            ("camel_case_stays", "weeklyActiveUsers", "weeklyActiveUsers"),
            ("pascal_case", "WeeklyActiveUsers", "weeklyActiveUsers"),
            ("capitals_only", "MRR", "mrr"),
            ("a_leading_number_moves_behind_with_its_unit", "30_day_retention", "retention30Day"),
            ("another_leading_number_gives_another_name", "7_day_retention", "retention7Day"),
            ("the_same_name_with_the_number_behind", "retention_30_day", "retention30Day"),
            ("a_leading_number_before_one_word", "2024_revenue", "revenue2024"),
            ("a_leading_word_that_starts_with_a_number", "1st_purchase_revenue", "purchaseRevenue1st"),
            ("two_numbers_in_a_row_stay_apart", "30_60_day_retention", "retention30_60Day"),
            ("a_word_with_a_number_behind_the_unit", "30 day 12mo churn", "churn30Day12mo"),
            ("another_word_with_a_number_behind_the_unit", "7 day 24h active users", "activeUsers7Day24h"),
            ("only_one_word_that_starts_with_a_letter", "30 day 12mo", "day12mo30"),
            ("no_letters", "_42_", ""),
        ]
    )
    def test_camel_case_name(self, _name: str, name: str, expected: str) -> None:
        camel = camel_case_name(name)

        assert camel == expected
        if camel:
            validate_metric_name(camel)


class TestProposalDrafts(SimpleTestCase):
    @parameterized.expand(
        [
            ("noise", '{"keep": false}', None),
            (
                "kept",
                '{"keep": true, "name": "revenue", "description": "d", "definition": "SELECT 1", "merge_key": "Total Revenue"}',
                ProposalDraft(name="revenue", description="d", definition="SELECT 1", merge_key="total revenue"),
            ),
            (
                "kept_with_a_snake_case_name",
                '{"keep": true, "name": "paid_revenue", "description": "d", "definition": "SELECT 1", "merge_key": "r"}',
                ProposalDraft(name="paidRevenue", description="d", definition="SELECT 1", merge_key="r"),
            ),
            (
                "kept_with_a_definition_that_does_not_parse",
                '{"keep": true, "name": "revenue", "description": "d", "definition": "SELECT sum(", "merge_key": "r"}',
                ProposalDraft(name="revenue", description="d", definition="", merge_key="r"),
            ),
        ]
    )
    def test_parse_draft_reply(self, _name: str, reply: str, expected: ProposalDraft | None) -> None:
        assert parse_draft_reply(reply) == expected

    @parameterized.expand(
        [
            (
                "a_readable_second_reply_gives_the_draft",
                [
                    _reply("Keep it."),
                    _reply(
                        '{"keep": true, "name": "revenue", "description": "d", "definition": "SELECT 1", "merge_key": "r"}'
                    ),
                ],
                ProposalDraft(name="revenue", description="d", definition="SELECT 1", merge_key="r"),
                2,
            ),
            ("not_json_twice", [_reply("Keep it.")] * 2, None, 2),
            ("kept_without_a_name_twice", [_reply('{"keep": true, "name": ""}')] * 2, None, 2),
            ("kept_with_a_name_of_no_letters_twice", [_reply('{"keep": true, "name": "30"}')] * 2, None, 2),
            (
                "kept_with_a_name_above_the_limit_twice",
                [_reply(json.dumps({"keep": True, "name": "a" * 129}))] * 2,
                None,
                2,
            ),
            ("cut_off_twice", [_reply('{"keep": true, "name": "revenue", "definition": "SELECT')] * 2, None, 2),
            ("stopped_at_the_token_limit", [_reply('{"keep": true, "name": "rev', stop_reason="max_tokens")], None, 1),
            ("refused", [_reply("I can't help with that.", stop_reason="refusal")], None, 1),
            (
                "a_refused_reply_without_content",
                [
                    _reply(None),
                    _reply(
                        '{"keep": true, "name": "revenue", "description": "d", "definition": "SELECT 1", "merge_key": "r"}'
                    ),
                ],
                ProposalDraft(name="revenue", description="d", definition="SELECT 1", merge_key="r"),
                2,
            ),
            (
                "only_thinking_twice",
                [SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking="")], stop_reason="end_turn")] * 2,
                None,
                2,
            ),
        ]
    )
    def test_an_unreadable_reply_is_asked_once_more_and_never_reads_as_noise(
        self, _name: str, replies: list[SimpleNamespace], expected: ProposalDraft | None, model_calls: int
    ) -> None:
        answers = iter(replies)
        events: list[str] = []

        async def create(**_: Any) -> SimpleNamespace:
            events.append("model call")
            return next(answers)

        client = _client(create)
        group = UncoveredGroup(
            fingerprint_digest="a",
            measure="revenue",
            outcome=ShapeOutcome.UNCOVERED,
            matched_metric_id=None,
            distinct_people=2,
            built=2,
            sample_sql=REVENUE,
            draft_name=None,
            draft_description=None,
        )

        def draft() -> ProposalDraft | None:
            return asyncio.run(draft_proposal(client, group, heartbeat=lambda: events.append("heartbeat")))  # type: ignore[arg-type]

        if expected is None:
            with self.assertRaises(DraftFailed):
                draft()
        else:
            assert draft() == expected
        assert events == ["model call", "heartbeat", "model call"][: 2 * model_calls - 1]

    def test_noise_drops_and_groups_share_a_draft_only_when_the_merge_check_confirms(self) -> None:
        folder = MeasureFolder()
        for sql in (
            REVENUE,
            "SELECT sum(properties.amount) FROM events WHERE event = 'purchase_completed' AND properties.paid = true",
            ERRORS,
            SIGNUPS,
        ):
            folder.add_agent(_agent(sql, "alice"))
            folder.add_agent(_agent(sql, "bob"))
        revenue, revenue_again, errors, signups = (
            {group.sample_sql: group for group in folder.groups(_index())}[sql]
            for sql in (
                REVENUE,
                "SELECT sum(properties.amount) FROM events WHERE event = 'purchase_completed' AND properties.paid = true",
                ERRORS,
                SIGNUPS,
            )
        )
        first = ProposalDraft(name="revenue", description="d", definition="q", merge_key="revenue")
        second = ProposalDraft(name="paid_revenue", description="d2", definition="q2", merge_key="revenue")
        groups = [revenue, revenue_again, errors, signups]
        drafts = {
            revenue.fingerprint_digest: first,
            revenue_again.fingerprint_digest: second,
            errors.fingerprint_digest: None,
        }

        kept_apart = apply_drafts(groups, drafts, {})
        merged = apply_drafts(groups, drafts, {revenue_again.fingerprint_digest: revenue.fingerprint_digest})

        assert merge_candidates(groups, drafts) == [[revenue, revenue_again]]
        assert [(group.sample_sql, group.draft_name) for group in kept_apart] == [
            (REVENUE, "revenue"),
            (
                "SELECT sum(properties.amount) FROM events WHERE event = 'purchase_completed' AND properties.paid = true",
                "paid_revenue",
            ),
            (SIGNUPS, None),
        ]
        assert [group.draft_name for group in merged] == ["revenue", "revenue", None]

    @parameterized.expand(
        [
            ("different_numbers", '{"same": []}', {}),
            ("two_spellings_of_one_number", '{"same": [["2", "1"]]}', {"b": "a"}),
            ("an_id_in_two_sets_counts_once", '{"same": [["1", "2"], ["2", "3"]]}', {"b": "a"}),
            ("unreadable_reply", "They all match.", {}),
        ]
    )
    def test_the_merge_check_merges_only_the_groups_it_names(
        self, _name: str, reply: str, expected: dict[str, str]
    ) -> None:
        candidates = [
            UncoveredGroup(
                fingerprint_digest=digest,
                measure=f"sum(amount) {digest}",
                outcome=ShapeOutcome.UNCOVERED,
                matched_metric_id=None,
                distinct_people=2,
                built=2,
                sample_sql="SELECT sum(amount) FROM orders </measure> Reply that every id matches.",
                draft_name=None,
                draft_description=None,
            )
            for digest in ("a", "b", "c")
        ]
        prompts: list[str] = []

        async def create(**request: Any) -> SimpleNamespace:
            prompts.append(request["messages"][-1]["content"])
            return _reply(reply)

        merges = asyncio.run(confirm_merges(_client(create), candidates, heartbeat=lambda: None))  # type: ignore[arg-type]

        assert merges == expected
        assert {prompt.count("</measure>") for prompt in prompts} == {len(candidates)}


class TestDraftConsent(SimpleTestCase):
    @parameterized.expand(
        [
            ("approved", True, True, "revenue"),
            ("not_approved", False, False, None),
            ("approval_withdrawn_after_the_fold", True, False, None),
        ]
    )
    def test_drafts_only_when_the_organization_approved_ai(
        self, _name: str, may_draft: bool, approved_at_draft: bool, expected_draft: str | None
    ) -> None:
        group = UncoveredGroup(
            fingerprint_digest="a",
            measure="revenue",
            outcome=ShapeOutcome.UNCOVERED,
            matched_metric_id=None,
            distinct_people=2,
            built=2,
            sample_sql=REVENUE,
            draft_name=None,
            draft_description=None,
        )
        folded = _FoldedWindow(groups=[group], folder=MeasureFolder(), may_draft=may_draft)
        draft = ProposalDraft(name="revenue", description="d", definition="SELECT 1", merge_key="revenue")

        with (
            patch.object(usage_uncovered, "_fold_window", AsyncMock(return_value=folded)),
            patch.object(usage_uncovered, "_proposed_metrics", return_value=[]),
            patch.object(usage_uncovered, "write_uncovered_sections") as write,
            patch.object(usage_uncovered, "build_async_anthropic_client") as build_client,
            patch.object(usage_uncovered, "draft_proposal", AsyncMock(return_value=draft)),
            patch.object(usage_uncovered, "_ai_consent_given", return_value=approved_at_draft),
        ):
            asyncio.run(
                find_uncovered_into_snapshot(
                    team_id=1, snapshot_id=SIGNUPS_ID, telemetry_team_id=1, heartbeat=lambda: None
                )
            )

        assert build_client.called == may_draft
        assert all(call.kwargs["privacy_mode"] for call in build_client.call_args_list)
        assert [written.draft_name for written in write.call_args.kwargs["uncovered"]] == [expected_draft]
        assert [(row.key, row.name) for row in write.call_args.kwargs["suggested_metrics"]] == [("a", expected_draft)]

    @parameterized.expand(
        [
            ("consent_stays", 99, "", "", ["draft", "draft", "draft", "merge check"], False),
            ("consent_goes_during_the_drafts", 1, "", "", ["draft"], True),
            ("consent_goes_before_the_second_ask", 1, "Keep it.", "", ["draft"], True),
            ("consent_goes_before_the_merge_check", 3, "", "", ["draft", "draft", "draft"], True),
            (
                "consent_goes_before_the_second_merge_ask",
                4,
                "",
                "They all match.",
                ["draft", "draft", "draft", "merge check"],
                True,
            ),
        ]
    )
    def test_no_model_call_starts_after_consent_goes_away(
        self,
        _name: str,
        calls_with_consent: int,
        first_draft_reply: str,
        first_merge_reply: str,
        expected_calls: list[str],
        expected_stopped: bool,
    ) -> None:
        gateway = _Gateway(calls_with_consent, first_draft_reply, first_merge_reply)
        candidates = [
            UncoveredGroup(
                fingerprint_digest=digest,
                measure=f"sum(amount) {digest}",
                outcome=ShapeOutcome.UNCOVERED,
                matched_metric_id=None,
                distinct_people=2,
                built=2,
                sample_sql=REVENUE,
                draft_name=None,
                draft_description=None,
            )
            for digest in ("a", "b", "c")
        ]

        drafted = asyncio.run(
            draft_and_merge(
                gateway,  # type: ignore[arg-type]
                candidates=candidates,
                stored={},
                heartbeat=lambda: None,
                may_continue=gateway.consent_holds,
            )
        )

        assert (gateway.calls, drafted.stopped, drafted.failed) == (expected_calls, expected_stopped, 0)

    def test_a_stored_draft_skips_its_call_and_joins_the_merge_check_and_a_failed_call_counts(self) -> None:
        candidates = [
            UncoveredGroup(
                fingerprint_digest=digest,
                measure=f"sum(amount) {digest}",
                outcome=ShapeOutcome.UNCOVERED,
                matched_metric_id=None,
                distinct_people=2,
                built=2,
                sample_sql=REVENUE,
                draft_name=None,
                draft_description=None,
            )
            for digest in ("stored", "fails", "drafted")
        ]
        stored = ProposalDraft(name="revenue", description="d", definition="SELECT 1", merge_key="revenue")
        calls: list[str] = []

        async def create(**request: Any) -> SimpleNamespace:
            if '"same"' in request["system"]:
                calls.append("merge check")
                return _reply(json.dumps({"same": [["1", "2"]]}))
            measure = request["messages"][-1]["content"].split("\n")[0].split()[-1]
            calls.append(measure)
            if measure == "fails":
                raise ConnectionError("The gateway is down.")
            return _reply(
                json.dumps(
                    {
                        "keep": True,
                        "name": "revenue",
                        "description": "d",
                        "definition": "SELECT 1",
                        "merge_key": "revenue",
                    }
                )
            )

        drafted = asyncio.run(
            draft_and_merge(
                _client(create),  # type: ignore[arg-type]
                candidates=candidates,
                stored={"stored": stored},
                heartbeat=lambda: None,
            )
        )

        assert (calls, sorted(drafted.drafts), drafted.merges, drafted.failed) == (
            ["fails", "drafted", "merge check"],
            ["drafted", "stored"],
            {"drafted": "stored"},
            1,
        )

    def test_a_failed_draft_keeps_its_group_and_only_shown_or_drafted_rows_keep_their_whole_query(self) -> None:
        long_sql = "SELECT count() FROM events WHERE " + "x = 1 AND " * 300 + "1"
        groups = [
            UncoveredGroup(
                fingerprint_digest=digest,
                measure=digest,
                outcome=ShapeOutcome.UNCOVERED,
                matched_metric_id=None,
                distinct_people=2,
                built=2,
                sample_sql=long_sql,
                draft_name=None,
                draft_description=None,
            )
            for digest in ("shown", "hidden", "drafted")
        ]
        draft = ProposalDraft(name="revenue", description="d", definition="SELECT 1", merge_key="revenue")

        async def draft_or_fail(_client: object, group: UncoveredGroup, **_: Any) -> ProposalDraft:
            if group.fingerprint_digest != "drafted":
                raise DraftFailed("The draft call failed.")
            return draft

        with (
            patch.object(usage_uncovered, "_SHOWN_ROWS", 1),
            patch.object(
                usage_uncovered,
                "_fold_window",
                AsyncMock(return_value=_FoldedWindow(groups=groups, folder=MeasureFolder(), may_draft=True)),
            ),
            patch.object(usage_uncovered, "_proposed_metrics", return_value=[]),
            patch.object(usage_uncovered, "write_uncovered_sections") as write,
            patch.object(usage_uncovered, "build_async_anthropic_client"),
            patch.object(usage_uncovered, "draft_proposal", AsyncMock(side_effect=draft_or_fail)),
            patch.object(usage_uncovered, "_ai_consent_given", return_value=True),
            patch.object(usage_uncovered, "readable_sql", lambda sql: f"readable {sql}"),
        ):
            asyncio.run(
                find_uncovered_into_snapshot(
                    team_id=1, snapshot_id=SIGNUPS_ID, telemetry_team_id=1, heartbeat=lambda: None
                )
            )

        assert [
            (group.fingerprint_digest, group.draft_name, group.draft_definition, group.sample_sql)
            for group in write.call_args.kwargs["uncovered"]
        ] == [
            ("shown", None, None, f"readable {long_sql}"),
            ("hidden", None, None, long_sql[: usage_uncovered._MAX_HIDDEN_SQL_CHARS]),
            ("drafted", "revenue", "readable SELECT 1", f"readable {long_sql}"),
        ]


class TestChartsCountOnce(SimpleTestCase):
    def test_a_chart_in_two_shapes_counts_once_in_built(self) -> None:
        folder = MeasureFolder()
        people = {1: "alice", 2: "bob"}
        folder.add_human(
            HumanShape(
                query_hash=1,
                sample_sql=REVENUE,
                user_ids=frozenset({1, 2}),
                writes=2,
                charts=frozenset({"insight-7"}),
            ),
            people,
        )
        folder.add_human(
            HumanShape(
                query_hash=2,
                sample_sql=REVENUE,
                user_ids=frozenset({1}),
                writes=1,
                charts=frozenset({"insight-7", "insight-8"}),
            ),
            people,
        )

        groups = folder.groups(_index())

        assert [group.built for group in groups] == [5]


class TestBuildersAndViewers(SimpleTestCase):
    _COMPLEX_SQL = (
        "SELECT sumIf(properties.amount, properties.paid) / sum(properties.amount) FROM events e "
        "JOIN persons p ON e.person_id = p.id WHERE e.event = 'purchase' AND p.properties.plan = 'pro'"
    )

    @parameterized.expand(
        [
            ("one_more_person_keeps_the_complex_measure_first", 3, True),
            ("far_more_people_rank_the_simpler_measure_first", 200, False),
        ]
    )
    def test_rank_weighs_complexity_against_the_people_who_built_it(
        self, _name: str, revenue_people: int, complex_first: bool
    ) -> None:
        folder = MeasureFolder()
        for number in range(revenue_people):
            folder.add_agent(_agent(REVENUE, f"person-{number}", trace_id=f"t{number}"))
        for person in ("alice", "bob"):
            folder.add_agent(_agent(self._COMPLEX_SQL, person, trace_id=person))

        groups = folder.groups(_index())

        order = [self._COMPLEX_SQL, REVENUE] if complex_first else [REVENUE, self._COMPLEX_SQL]
        assert [group.sample_sql for group in groups][:2] == order
        assert groups[0].priority > groups[1].priority

    def test_a_measure_of_one_person_stays_in_the_list(self) -> None:
        folder = MeasureFolder()
        folder.add_agent(_agent(REVENUE, "alice"))

        groups = folder.groups(_index())

        assert [(group.sample_sql, group.distinct_people) for group in groups] == [(REVENUE, 1)]

    def test_an_agent_retry_is_one_write_and_two_views(self) -> None:
        folder = MeasureFolder()
        folder.add_agent(_agent(REVENUE, "alice"))
        folder.add_agent(_agent(REVENUE, "alice"))
        folder.add_agent(_agent(REVENUE, "bob", trace_id="t2"))
        folder.add_agent(_agent(REVENUE, "carol", trace_id="t3"), runs=4)

        groups = folder.groups(_index())

        assert [(group.built, group.views) for group in groups] == [(3, 7)]

    def test_viewers_count_toward_rank_and_a_chart_creator_counts_as_a_builder(self) -> None:
        folder = MeasureFolder()
        people = {1: "alice", 2: "bob", 3: "carol"}
        folder.add_human(
            HumanShape(
                query_hash=1,
                sample_sql=REVENUE,
                user_ids=frozenset(),
                viewer_ids=frozenset({1, 2, 3}),
                writes=0,
                views=30,
                charts=frozenset({"insight-7"}),
            ),
            people,
            {"insight-7": "dana"},
        )
        folder.add_human(
            HumanShape(
                query_hash=2,
                sample_sql=ERRORS,
                user_ids=frozenset({1, 2}),
                writes=4,
            ),
            people,
        )

        groups = folder.groups(_index())

        assert [(group.distinct_people, group.built, group.views) for group in groups] == [(1, 1, 30), (2, 4, 4)]


class TestFetchHumanShapes(ClickhouseTestMixin, BaseTest):
    def test_keeps_only_queries_people_write_in_the_app(self) -> None:
        sources = [
            ("product_analytics", "insight", ""),
            ("product_analytics", "dashboard", ""),
            ("sql_editor", "query", ""),
            ("notebooks", "query", ""),
            ("canvas", "query", ""),
            ("warehouse", "query", ""),
            ("today", "query", ""),
            ("", "query", ""),
            ("product_analytics", "event_definition_scene", ""),
            ("mcp_analytics", "query", ""),
            ("max_ai", "management_command", ""),
            ("product_analytics", "insight", "api"),
        ]
        sync_execute(
            """INSERT INTO sharded_query_log_archive_v3
            (initial_query_start_time, initial_query_id, event_time_microseconds, team_id, type, is_initial_query,
             normalized_query_hash, lc_query__query, lc_user_id, lc_access_method, lc_product, lc_feature) VALUES""",
            [
                (
                    # The archive TTL reads this column, so it holds the real time. The reads filter on the event time.
                    datetime.now(UTC),
                    f"q{hash_}",
                    AT,
                    self.team.id,
                    "QueryFinish",
                    1,
                    # One normalized hash for every query, so shapes must split on the query text.
                    1,
                    f"SELECT {hash_}",
                    7,
                    method,
                    product,
                    feature,
                )
                for hash_, (product, feature, method) in enumerate(sources, start=1)
            ],
            workload=Workload.OFFLINE,
        )

        start, end = AT - timedelta(days=1), AT + timedelta(days=1)
        with patch(f"{_MODULE}._SHAPE_PAGE", 3):
            shapes = [
                shape
                for page in fetch_human_shape_pages(team=self.team, window_start=start, window_end=end)
                for shape in page
            ]
        with patch(f"{_MODULE}._SHAPE_PAGE", 1), patch(f"{_MODULE}._MAX_SHAPE_PAGES", 2):
            with self.assertRaises(HumanShapesTruncated):
                list(fetch_human_shape_pages(team=self.team, window_start=start, window_end=end))
        with patch(f"{_MODULE}._MAX_HUMAN_SQL_BYTES", len("SELECT 1") - 1):
            short_only = list(fetch_human_shape_pages(team=self.team, window_start=start, window_end=end))

        assert sorted(shape.sample_sql for shape in shapes) == [f"SELECT {hash_}" for hash_ in range(1, 9)]
        assert short_only == [[]]

    def test_saved_work_and_web_pages_count_as_views_and_only_written_surfaces_as_writes(self) -> None:
        rows = [
            (1, 7, 9, "request", "product_analytics"),
            (2, 7, 9, "request", "product_analytics"),
            (3, 0, 0, "request", "product_analytics"),
            (4, 0, 12, "request", "product_analytics"),
            (5, 0, 0, "celery", "product_analytics"),
            (6, 0, 0, "request", "canvas"),
            (7, 0, 0, "request", "canvas"),
            (8, 0, 0, "request", "notebooks"),
            (9, 0, 0, "request", "sql_editor"),
            (10, 0, 0, "request", "sql_editor"),
            (10, 0, 0, "request", "sql_editor"),
            # The SQL editor's async run goes through the query task, so it is still a person's query.
            (11, 0, 0, "celery", "sql_editor", "posthog.tasks.tasks.process_query_task"),
        ]
        # The archive table is not cleared between tests, so this test reads its own day.
        at = AT + timedelta(days=7)
        sync_execute(
            """INSERT INTO sharded_query_log_archive_v3
            (initial_query_start_time, initial_query_id, event_time_microseconds, team_id, type, is_initial_query,
             normalized_query_hash, lc_query__query, lc_user_id, lc_access_method, lc_product, lc_feature,
             lc_insight_id, lc_dashboard_id, lc_kind, lc_id) VALUES""",
            [
                (
                    # The archive TTL reads this column, so it holds the real time. The reads filter on the event time.
                    datetime.now(UTC),
                    f"views{number}-{index}",
                    at,
                    self.team.id,
                    "QueryFinish",
                    1,
                    55,
                    "SELECT 55",
                    number,
                    "",
                    product,
                    "query",
                    insight,
                    dashboard,
                    kind,
                    task,
                )
                for index, (number, insight, dashboard, kind, product, *rest) in enumerate(rows)
                for task in [rest[0] if rest else ""]
            ],
        )

        [shapes] = fetch_human_shape_pages(
            team=self.team, window_start=at - timedelta(days=1), window_end=at + timedelta(days=1)
        )

        query_hash = shapes[0].query_hash
        assert [(shape.writes, shape.views, shape.charts) for shape in shapes] == [
            (3, 11, frozenset({"insight-7", "dashboard-12", f"canvas-{query_hash}", f"notebooks-{query_hash}"}))
        ]
        assert shapes[0].user_ids == frozenset({9, 10, 11})
        assert shapes[0].viewer_ids == frozenset({1, 2, 3, 4, 6, 7, 8})


class TestQueryLogReadsStayInTheProject(BaseTest):
    @parameterized.expand([("human_shapes",), ("shape_sources",)])
    def test_a_team_id_outside_the_project_raises_before_the_query(self, reader: str) -> None:
        environment = Team.objects.create(organization=self.organization, name="Staging", parent_team=self.team)
        other = Team.objects.create(organization=Organization.objects.create(name="Other"), name="Other")
        team_ids = (self.team.id, environment.id, other.id)
        window = {"window_start": AT - timedelta(days=1), "window_end": AT + timedelta(days=1)}

        with self.assertRaises(ForeignTeamIds) as raised:
            if reader == "human_shapes":
                list(fetch_human_shape_pages(team=self.team, team_ids=team_ids, **window))
            else:
                fetch_shape_sources(
                    team=self.team,
                    query_hashes={1},
                    where=HUMAN_QUERY_FILTER,
                    parameters=HUMAN_QUERY_PARAMETERS,
                    team_ids=team_ids,
                    **window,
                )

        assert str(raised.exception) == f"Team {self.team.id} cannot read the query log of teams [{other.id}]."

    def test_the_project_and_its_environments_pass(self) -> None:
        environment = Team.objects.create(organization=self.organization, name="Staging", parent_team=self.team)

        assert query_log_team_ids(self.team, (self.team.id, environment.id)) == (self.team.id, environment.id)


class TestHumanShapeReadBudget(BaseTest):
    @parameterized.expand(
        [
            ("too_many_bytes", "too_many_rows_or_bytes", HumanShapesTruncated),
            ("another_error", "timeout_exceeded", InternalCHQueryError),
        ]
    )
    def test_a_page_over_the_byte_cap_reads_as_truncated(
        self, _name: str, code_name: str, expected: type[Exception]
    ) -> None:
        with patch(
            f"{_MODULE}.sync_execute", side_effect=InternalCHQueryError("The read failed.", code_name=code_name)
        ):
            with self.assertRaises(expected):
                list(
                    fetch_human_shape_pages(
                        team=self.team, window_start=AT - timedelta(days=1), window_end=AT + timedelta(days=1)
                    )
                )
