from datetime import UTC, date, datetime, timedelta
from typing import Optional

from django.test import SimpleTestCase

from parameterized import parameterized

from products.autoresearch.backend.training.evidence import ResearchEvidence
from products.autoresearch.backend.training.research_mode import decide_verdict, return_to_search_reason

NOW = datetime(2026, 9, 11, 2, tzinfo=UTC)


def _evidence(runs_since_gain: int = 0, first_outcome_due: Optional[date] = None) -> ResearchEvidence:
    return ResearchEvidence(
        research_runs_since_gain=runs_since_gain,
        champion_validated_dates=0 if first_outcome_due else 4,
        first_outcome_due=first_outcome_due,
        consecutive_failed_runs=0,
    )


class TestDecideVerdict(SimpleTestCase):
    @parameterized.expand(
        [
            ("continue_searches", "continue", "scheduled", None, "refresh", "agent", (True, "search", None)),
            (
                "needs_attention_stops_research",
                "needs_attention",
                "explore",
                None,
                "search",
                None,
                (True, "needs_attention", None),
            ),
            (
                "refresh_only_after_three_runs_without_a_gain",
                "refresh_only",
                "scheduled",
                _evidence(runs_since_gain=3),
                "search",
                None,
                (True, "refresh", None),
            ),
            (
                "refresh_only_after_two_runs_is_not_supported",
                "refresh_only",
                "scheduled",
                _evidence(runs_since_gain=2),
                "search",
                None,
                (False, None, "not_supported"),
            ),
            (
                "refresh_only_without_evidence_is_not_supported",
                "refresh_only",
                "scheduled",
                None,
                "search",
                None,
                (False, None, "not_supported"),
            ),
            (
                "wait_for_outcomes_before_the_first_result",
                "wait_for_outcomes",
                "explore",
                _evidence(first_outcome_due=date(2026, 9, 20)),
                "search",
                None,
                (True, "waiting_for_outcomes", None),
            ),
            (
                "wait_for_outcomes_with_a_validated_champion_is_not_supported",
                "wait_for_outcomes",
                "explore",
                _evidence(),
                "search",
                None,
                (False, None, "not_supported"),
            ),
            (
                "a_refresh_run_keeps_refresh",
                "refresh_only",
                "refresh",
                _evidence(runs_since_gain=5),
                "refresh",
                "agent",
                (True, None, None),
            ),
            (
                "a_rescue_run_can_raise_attention",
                "needs_attention",
                "rescue",
                None,
                "search",
                None,
                (True, "needs_attention", None),
            ),
            (
                "a_manual_run_is_advice_only",
                "needs_attention",
                "manual",
                None,
                "search",
                None,
                (False, None, "advice_only"),
            ),
            (
                "a_run_with_no_reason_is_advice_only",
                "continue",
                None,
                None,
                "refresh",
                "agent",
                (False, None, "advice_only"),
            ),
            (
                "a_persons_mode_wins",
                "continue",
                "scheduled",
                None,
                "refresh",
                "person",
                (False, None, "person_hold"),
            ),
            (
                "a_persons_search_hands_the_mode_back",
                "refresh_only",
                "scheduled",
                _evidence(runs_since_gain=3),
                "search",
                "person",
                (True, "refresh", None),
            ),
        ]
    )
    def test_decide_verdict(
        self,
        _name: str,
        verdict: str,
        kickoff_reason: Optional[str],
        evidence: Optional[ResearchEvidence],
        current_mode: str,
        current_source: Optional[str],
        expected: tuple[bool, Optional[str], Optional[str]],
    ) -> None:
        decision = decide_verdict(
            verdict=verdict,
            kickoff_reason=kickoff_reason,
            evidence=evidence,
            current_mode=current_mode,
            current_source=current_source,
        )

        assert (decision.applied, decision.mode, decision.not_applied_reason) == expected


class TestReturnToSearchReason(SimpleTestCase):
    @parameterized.expand(
        [
            ("waiting_with_two_validated_dates_waits", "waiting_for_outcomes", "agent", 1, {"validated": 2}, False),
            ("waiting_with_three_validated_dates_searches", "waiting_for_outcomes", "agent", 1, {"validated": 3}, True),
            ("waiting_without_a_champion_searches", "waiting_for_outcomes", "agent", 1, {"has_champion": False}, True),
            ("refresh_keeps_refreshing", "refresh", "agent", 95, {"last_search_days_ago": 89}, False),
            ("refresh_searches_after_90_days", "refresh", "agent", 95, {"last_search_days_ago": 90}, True),
            ("refresh_counts_from_the_change_with_no_search", "refresh", "agent", 89, {}, False),
            ("refresh_searches_for_a_persons_suggestion", "refresh", "agent", 1, {"suggestion": True}, True),
            ("refresh_without_a_refittable_champion_searches", "refresh", "agent", 1, {"refittable": False}, True),
            ("needs_attention_holds_for_29_days", "needs_attention", "agent", 29, {}, False),
            ("needs_attention_searches_after_30_days", "needs_attention", "agent", 30, {}, True),
            ("a_persons_needs_attention_holds", "needs_attention", "person", 120, {}, False),
            ("a_persons_refresh_holds_for_a_suggestion", "refresh", "person", 1, {"suggestion": True}, False),
        ]
    )
    def test_return_to_search_reason(
        self,
        _name: str,
        mode: str,
        source: str,
        changed_days_ago: int,
        facts: dict,
        expected_return: bool,
    ) -> None:
        last_search_days_ago = facts.get("last_search_days_ago")
        reason = return_to_search_reason(
            mode=mode,
            source=source,
            changed_at=NOW - timedelta(days=changed_days_ago),
            has_champion=facts.get("has_champion", True),
            champion_refittable=facts.get("refittable", True),
            champion_validated_dates=facts.get("validated", 0),
            user_suggestion_queued=facts.get("suggestion", False),
            last_search_at=NOW - timedelta(days=last_search_days_ago) if last_search_days_ago is not None else None,
            now=NOW,
        )

        assert (reason is not None) == expected_return
