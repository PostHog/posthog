import threading
from collections.abc import Callable
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized
from posthoganalytics import FeatureFlagResult
from prometheus_client import REGISTRY

from posthog.dataclasses import frozen
from posthog.integrations import rollout
from posthog.integrations.rollout import (
    ALL_KINDS,
    DUAL_WRITE_FLAG,
    SHADOW_READ_FLAG,
    SHADOW_READ_OFF,
    RolloutUnavailable,
    ShadowReadSettings,
    TeamGone,
    cached_shadow_read_settings,
    confirmed_dual_write_kinds,
    dual_write_enabled,
    dual_write_kinds,
    dual_write_kinds_for_teams,
    dual_write_kinds_or_unknown_for_teams,
    fresh_dual_write_enabled,
    fresh_shadow_read_settings,
    require_team_kinds,
    reset_caches,
    shadow_read_enabled,
    shadow_read_off_everywhere,
    shadow_read_payload_kinds,
    shadow_read_settings,
)
from posthog.models import Team

FLAG_ERRORS = "integrations_service_rollout_flag_errors_total"
MISSING_TEAM_ID = 987_654_321


def _flag_result(payload: Any = None, enabled: bool = True) -> FeatureFlagResult:
    return FeatureFlagResult(key=DUAL_WRITE_FLAG, enabled=enabled, variant=None, payload=payload, reason=None)


def _flag_errors() -> float:
    return REGISTRY.get_sample_value(FLAG_ERRORS) or 0.0


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@frozen
class _Evaluation:
    flag: str
    distinct_id: str
    groups: dict[str, str]
    person_properties: dict[str, str]


# Each flag's outcome is a result, None, an exception to raise, or a list with one outcome per call.
class _FakeFlagsSdk:
    def __init__(self, outcomes: dict[str, Any], definitions: list[dict[str, Any]] | None) -> None:
        self.outcomes = outcomes
        self.definitions = definitions
        self.definitions_error: Exception | None = None
        self.disabled = False
        self.calls: list[str] = []
        self.evaluations: list[_Evaluation] = []

    def setup(self) -> "_FakeFlagsSdk":
        self.calls.append("setup")
        return self

    def get_feature_flag_result(
        self,
        flag: str,
        distinct_id: str,
        *,
        groups: dict[str, str],
        person_properties: dict[str, str],
        **_kwargs: Any,
    ) -> FeatureFlagResult | None:
        self.calls.append("get_feature_flag_result")
        self.evaluations.append(
            _Evaluation(flag=flag, distinct_id=distinct_id, groups=groups, person_properties=person_properties)
        )
        outcome = self.outcomes[flag]
        if isinstance(outcome, list):
            outcome = outcome.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def feature_flag_definitions(self) -> list[dict[str, Any]] | None:
        self.calls.append("feature_flag_definitions")
        if self.definitions_error is not None:
            raise self.definitions_error
        return self.definitions

    def evaluated_flags(self) -> list[str]:
        return [evaluation.flag for evaluation in self.evaluations]


class TestDualWriteRollout(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        reset_caches()
        self.addCleanup(reset_caches)

    def _flag(
        self,
        result: FeatureFlagResult | None = None,
        side_effect: Any = None,
        definitions: list[dict[str, Any]] | None = None,
    ) -> MagicMock:
        mock = MagicMock(return_value=result, side_effect=side_effect)
        for name, value in (
            ("setup", MagicMock(return_value=MagicMock(disabled=False))),
            ("get_feature_flag_result", mock),
            ("feature_flag_definitions", MagicMock(return_value=definitions)),
        ):
            patcher = patch.object(rollout.posthoganalytics, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return mock

    @parameterized.expand(
        [
            ("dict", {"kinds": ["slack", "github"]}, frozenset({"slack", "github"})),
            ("json_string", '{"kinds": ["slack", "github"]}', frozenset({"slack", "github"})),
            ("json_bytes", b'{"kinds": ["slack"]}', frozenset({"slack"})),
            ("wildcard", {"kinds": ["*"]}, frozenset({ALL_KINDS})),
            ("wildcard_with_other_kinds", {"kinds": ["slack", "*"]}, frozenset({ALL_KINDS})),
            ("empty_kinds", {"kinds": []}, frozenset()),
            ("no_payload", None, frozenset()),
            ("malformed_json", '{"kinds": ["slack"', frozenset()),
            ("json_string_not_object", '"slack"', frozenset()),
            ("list_payload", ["slack"], frozenset()),
            ("missing_kinds_key", {"kind": ["slack"]}, frozenset()),
            ("kinds_not_list", {"kinds": "slack"}, frozenset()),
            ("kind_not_string", {"kinds": ["slack", 1]}, frozenset()),
            ("empty_kind", {"kinds": [""]}, frozenset()),
            ("boolean_payload", True, frozenset()),
            ("deeply_nested_json", "[" * 100_000 + "]" * 100_000, frozenset()),
        ]
    )
    def test_payload_sets_kinds(self, _name: str, payload: Any, expected: frozenset[str]) -> None:
        self._flag(_flag_result(payload))

        assert dual_write_kinds(self.team.id) == expected
        assert dual_write_kinds_for_teams([self.team.id]) == {self.team.id: expected}
        assert require_team_kinds(self.team.id) == expected

    @parameterized.expand(
        [
            ("listed_kind", _flag_result({"kinds": ["slack", "github"]}), "slack", True),
            ("unlisted_kind", _flag_result({"kinds": ["slack", "github"]}), "hubspot", False),
            ("wildcard", _flag_result({"kinds": ["*"]}), "hubspot", True),
            ("flag_off", _flag_result(None, enabled=False), "slack", False),
            ("flag_off_with_false_payload", _flag_result({"kinds": ["*"]}, enabled=False), "slack", False),
            ("malformed", _flag_result("not json"), "slack", False),
        ]
    )
    def test_dual_write_enabled(self, _name: str, result: FeatureFlagResult, kind: str, expected: bool) -> None:
        self._flag(result)

        assert dual_write_enabled(self.team.id, kind) is expected

    def test_evaluates_flag_for_team_with_its_groups(self) -> None:
        evaluate = self._flag(_flag_result({"kinds": ["slack"]}))

        dual_write_kinds(self.team.id)

        evaluate.assert_called_once_with(
            DUAL_WRITE_FLAG,
            str(self.team.uuid),
            groups={"organization": str(self.team.organization_id), "project": str(self.team.id)},
            person_properties={"team_id": str(self.team.id)},
            group_properties={
                "organization": {"id": str(self.team.organization_id)},
                "project": {"id": str(self.team.id)},
            },
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )

    @parameterized.expand(
        [
            ("flag_missing", []),
            ("flag_deleted", [{"key": DUAL_WRITE_FLAG, "active": True, "deleted": True}]),
            ("flag_disabled", [{"key": DUAL_WRITE_FLAG, "active": False}]),
            ("other_flags_only", [{"key": "another-flag", "active": True}]),
        ]
    )
    def test_undefined_flag_reads_off_and_is_cached(self, _name: str, definitions: list[dict[str, Any]]) -> None:
        evaluate = self._flag(side_effect=[None, _flag_result({"kinds": ["slack"]})], definitions=definitions)
        errors_before = _flag_errors()

        with self.assertNoLogs(level="WARNING"):
            assert dual_write_kinds(self.team.id) == frozenset()
            assert dual_write_kinds(self.team.id) == frozenset()
        assert evaluate.call_count == 1
        assert _flag_errors() == errors_before

    def test_disabled_sdk_reads_off_and_is_cached(self) -> None:
        assert rollout.posthoganalytics.setup().disabled
        errors_before = _flag_errors()

        with self.assertNoLogs(level="WARNING"):
            assert dual_write_kinds(self.team.id) == frozenset()
        with self.assertNumQueries(0):
            assert dual_write_kinds(self.team.id) == frozenset()
        assert _flag_errors() == errors_before

    @parameterized.expand(
        [
            ("raised_exception", RuntimeError("flag service down"), [{"key": DUAL_WRITE_FLAG, "active": True}]),
            ("no_result_for_active_flag", None, [{"key": DUAL_WRITE_FLAG, "active": True}]),
            ("no_result_definitions_not_loaded", None, None),
        ]
    )
    def test_failed_evaluation_reads_off_and_is_not_cached(
        self, _name: str, failure: Exception | None, definitions: list[dict[str, Any]] | None
    ) -> None:
        evaluate = self._flag(side_effect=[failure, _flag_result({"kinds": ["slack"]})], definitions=definitions)
        errors_before = _flag_errors()

        with self.assertLogs(level="WARNING") as logs:
            assert dual_write_kinds(self.team.id) == frozenset()
        assert _flag_errors() == errors_before + 1
        assert "flag service down" not in "\n".join(logs.output)

        assert dual_write_kinds(self.team.id) == frozenset({"slack"})
        assert evaluate.call_count == 2
        assert _flag_errors() == errors_before + 1

    @parameterized.expand(
        [
            ("raised_exception", RuntimeError("flag service down")),
            ("no_result_for_active_flag", None),
        ]
    )
    def test_checked_forms_tell_a_failed_evaluation_from_off(self, _name: str, failure: Exception | None) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        results = {str(self.team.uuid): failure, str(other_team.uuid): _flag_result({"kinds": ["slack"]})}

        def evaluate(_flag: str, distinct_id: str, **_kwargs: Any) -> FeatureFlagResult | None:
            result = results[distinct_id]
            if isinstance(result, Exception):
                raise result
            return result

        self._flag(side_effect=evaluate, definitions=[{"key": DUAL_WRITE_FLAG, "active": True}])

        with self.assertRaises(RolloutUnavailable) as raised:
            fresh_dual_write_enabled(self.team.id, "slack")
        assert raised.exception.team_id == self.team.id
        assert dual_write_kinds_or_unknown_for_teams([self.team.id, other_team.id, MISSING_TEAM_ID]) == {
            self.team.id: None,
            other_team.id: frozenset({"slack"}),
            MISSING_TEAM_ID: frozenset(),
        }
        assert fresh_dual_write_enabled(other_team.id, "slack") is True
        assert fresh_dual_write_enabled(MISSING_TEAM_ID, "slack") is False

    def test_fresh_check_reads_past_the_cache(self) -> None:
        evaluate = self._flag(_flag_result({"kinds": ["slack"]}))
        assert dual_write_enabled(self.team.id, "slack") is True

        evaluate.return_value = _flag_result(enabled=False)

        assert dual_write_enabled(self.team.id, "slack") is True
        assert fresh_dual_write_enabled(self.team.id, "slack") is False
        assert evaluate.call_count == 2

    def test_cache_expires_after_ttl(self) -> None:
        clock = _FakeClock()
        with patch.object(rollout, "_cache", rollout._ExpiringKinds(clock=clock)):
            evaluate = self._flag(_flag_result({"kinds": ["slack"]}))
            assert dual_write_kinds(self.team.id) == frozenset({"slack"})

            evaluate.return_value = _flag_result({"kinds": ["github"]})
            clock.now += rollout.CACHE_TTL_SECONDS - 0.1
            assert dual_write_kinds(self.team.id) == frozenset({"slack"})
            assert evaluate.call_count == 1

            clock.now += 0.1
            assert dual_write_kinds(self.team.id) == frozenset({"github"})
            assert evaluate.call_count == 2

    def test_missing_team_reads_off(self) -> None:
        evaluate = self._flag(_flag_result({"kinds": ["*"]}))

        assert dual_write_kinds(MISSING_TEAM_ID) == frozenset()
        assert dual_write_enabled(MISSING_TEAM_ID, "slack") is False
        assert dual_write_kinds_for_teams([MISSING_TEAM_ID]) == {MISSING_TEAM_ID: frozenset()}
        with self.assertRaises(TeamGone) as raised:
            require_team_kinds(MISSING_TEAM_ID)
        assert raised.exception.team_id == MISSING_TEAM_ID
        evaluate.assert_not_called()

    def test_require_team_kinds_raises_for_missing_team_with_cached_kinds(self) -> None:
        self._flag(_flag_result({"kinds": ["*"]}))
        rollout._cache.put(MISSING_TEAM_ID, frozenset({ALL_KINDS}))

        with self.assertRaises(TeamGone):
            require_team_kinds(MISSING_TEAM_ID)

    def test_bulk_issues_one_team_query_and_one_evaluation_per_team(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        results = {
            str(self.team.uuid): _flag_result({"kinds": ["slack"]}),
            str(other_team.uuid): _flag_result('{"kinds": ["*"]}'),
        }
        evaluate = self._flag(side_effect=lambda _flag, distinct_id, **_kwargs: results[distinct_id])
        expected = {
            self.team.id: frozenset({"slack"}),
            other_team.id: frozenset({ALL_KINDS}),
            MISSING_TEAM_ID: frozenset(),
        }

        with self.assertNumQueries(1):
            result = dual_write_kinds_for_teams([self.team.id, other_team.id, MISSING_TEAM_ID, self.team.id])
        assert result == expected
        assert evaluate.call_count == 2

        with self.assertNumQueries(1):
            assert dual_write_kinds_for_teams([self.team.id, other_team.id, MISSING_TEAM_ID]) == expected
        assert evaluate.call_count == 2

        with self.assertNumQueries(0):
            assert dual_write_kinds(other_team.id) == frozenset({ALL_KINDS})

    @parameterized.expand(
        [
            ("kind_enabled", _flag_result({"kinds": ["slack"]}), [], frozenset({"slack"})),
            ("flag_off", _flag_result(None, enabled=False), [], frozenset()),
            ("malformed_payload", _flag_result("not json"), [], frozenset()),
            ("undefined_flag", None, [], frozenset()),
            ("raised_exception", RuntimeError("flag service down"), [], None),
            ("no_result_for_active_flag", None, [{"key": DUAL_WRITE_FLAG, "active": True}], None),
            ("no_result_definitions_not_loaded", None, None, None),
        ]
    )
    def test_confirmed_kinds_report_a_failed_evaluation_as_unknown(
        self,
        _name: str,
        outcome: FeatureFlagResult | Exception | None,
        definitions: list[dict[str, Any]] | None,
        expected: frozenset[str] | None,
    ) -> None:
        self._flag(side_effect=[outcome], definitions=definitions)

        assert confirmed_dual_write_kinds([self.team.id, MISSING_TEAM_ID]) == {
            self.team.id: expected,
            MISSING_TEAM_ID: frozenset(),
        }

    def test_confirmed_kinds_read_past_a_cached_result(self) -> None:
        self._flag(side_effect=[_flag_result(None, enabled=False), _flag_result({"kinds": ["slack"]})])
        assert dual_write_kinds(self.team.id) == frozenset()

        assert confirmed_dual_write_kinds([self.team.id]) == {self.team.id: frozenset({"slack"})}

    def test_confirmed_kinds_report_a_disabled_sdk_as_unknown(self) -> None:
        assert rollout.posthoganalytics.setup().disabled

        assert confirmed_dual_write_kinds([self.team.id]) == {self.team.id: None}
        assert dual_write_kinds(self.team.id) == frozenset()


class TestShadowReadRollout(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        reset_caches()
        self.addCleanup(reset_caches)

    def _flags(
        self,
        shadow_read: Any = None,
        dual_write: Any = None,
        definitions: list[dict[str, Any]] | None = None,
    ) -> _FakeFlagsSdk:
        sdk = _FakeFlagsSdk(
            outcomes={SHADOW_READ_FLAG: shadow_read, DUAL_WRITE_FLAG: dual_write}, definitions=definitions
        )
        for name in ("setup", "get_feature_flag_result", "feature_flag_definitions"):
            patcher = patch.object(rollout.posthoganalytics, name, getattr(sdk, name))
            patcher.start()
            self.addCleanup(patcher.stop)
        return sdk

    @parameterized.expand(
        [
            ("dict", {"kinds": ["slack", "github"]}, ShadowReadSettings(kinds=frozenset({"slack", "github"}))),
            ("json_string", '{"kinds": ["slack"]}', ShadowReadSettings(kinds=frozenset({"slack"}))),
            ("json_bytes", b'{"kinds": ["slack"]}', ShadowReadSettings(kinds=frozenset({"slack"}))),
            ("wildcard", {"kinds": ["*"]}, ShadowReadSettings(kinds=frozenset({ALL_KINDS}))),
            ("wildcard_with_other_kinds", {"kinds": ["slack", "*"]}, ShadowReadSettings(kinds=frozenset({ALL_KINDS}))),
            ("empty_kinds", {"kinds": []}, ShadowReadSettings(kinds=frozenset())),
            ("no_payload", None, SHADOW_READ_OFF),
            ("sample_percent_missing", {"kinds": ["slack"]}, ShadowReadSettings(kinds=frozenset({"slack"}))),
            (
                "sample_percent_minimum",
                {"kinds": ["slack"], "sample_percent": 1},
                ShadowReadSettings(kinds=frozenset({"slack"}), sample_percent=1),
            ),
            (
                "sample_percent_middle_in_json_string",
                '{"kinds": ["slack"], "sample_percent": 25}',
                ShadowReadSettings(kinds=frozenset({"slack"}), sample_percent=25),
            ),
            (
                "sample_percent_maximum",
                {"kinds": ["slack"], "sample_percent": 100},
                ShadowReadSettings(kinds=frozenset({"slack"}), sample_percent=100),
            ),
        ]
    )
    def test_payload_sets_settings(self, _name: str, payload: Any, expected: ShadowReadSettings) -> None:
        self._flags(shadow_read=_flag_result(payload))

        with self.assertNoLogs(level="WARNING"):
            assert shadow_read_settings(self.team.id) == expected

    @parameterized.expand(
        [
            ("sample_percent_zero", {"kinds": ["slack"], "sample_percent": 0}),
            ("sample_percent_negative", {"kinds": ["slack"], "sample_percent": -5}),
            ("sample_percent_above_maximum", {"kinds": ["slack"], "sample_percent": 101}),
            ("sample_percent_string", {"kinds": ["slack"], "sample_percent": "50"}),
            ("sample_percent_float", {"kinds": ["slack"], "sample_percent": 50.0}),
            ("sample_percent_none", {"kinds": ["slack"], "sample_percent": None}),
            ("sample_percent_bool", {"kinds": ["slack"], "sample_percent": True}),
            ("sample_percent_list", {"kinds": ["slack"], "sample_percent": [50]}),
            ("sample_percent_zero_in_json_string", '{"kinds": ["slack"], "sample_percent": 0}'),
            ("malformed_json", '{"kinds": ["slack"'),
            ("list_payload", ["slack"]),
            ("missing_kinds_key", {"sample_percent": 50}),
            ("kind_not_string", {"kinds": ["slack", 1]}),
        ]
    )
    def test_malformed_payload_gives_no_kinds_and_one_warning(self, _name: str, payload: Any) -> None:
        self._flags(shadow_read=_flag_result(payload))

        with self.assertLogs(level="WARNING") as logs:
            assert shadow_read_settings(self.team.id) == SHADOW_READ_OFF
            assert shadow_read_enabled(self.team.id, "slack") is False
        malformed = [line for line in logs.output if "integrations_service_rollout_payload_malformed" in line]
        assert len(malformed) == 1
        assert SHADOW_READ_FLAG in malformed[0]
        assert len(logs.output) == 1

    @parameterized.expand(
        [
            ("both_hold_the_kind", {"kinds": ["slack"]}, {"kinds": ["slack"]}, True),
            ("dual_write_lacks_the_kind", {"kinds": ["slack"]}, {"kinds": ["github"]}, False),
            ("dual_write_flag_off", {"kinds": ["slack"]}, None, False),
            ("shadow_read_lacks_the_kind", {"kinds": ["github"]}, {"kinds": ["slack"]}, False),
            ("shadow_read_flag_off", None, {"kinds": ["slack"]}, False),
            ("shadow_read_wildcard", {"kinds": ["*"]}, {"kinds": ["slack"]}, True),
            ("dual_write_wildcard", {"kinds": ["slack"]}, {"kinds": ["*"]}, True),
            ("both_wildcard", {"kinds": ["*"]}, {"kinds": ["*"]}, True),
            ("shadow_read_sampled", {"kinds": ["slack"], "sample_percent": 1}, {"kinds": ["slack"]}, True),
        ]
    )
    def test_enabled_needs_both_flags(
        self,
        _name: str,
        shadow_payload: dict[str, Any] | None,
        dual_write_payload: dict[str, Any] | None,
        expected: bool,
    ) -> None:
        self._flags(
            shadow_read=_flag_result(shadow_payload, enabled=shadow_payload is not None),
            dual_write=_flag_result(dual_write_payload, enabled=dual_write_payload is not None),
        )

        assert shadow_read_enabled(self.team.id, "slack") is expected

    def test_false_result_with_payload_reads_off(self) -> None:
        self._flags(
            shadow_read=_flag_result({"kinds": ["*"]}, enabled=False), dual_write=_flag_result({"kinds": ["*"]})
        )

        assert shadow_read_settings(self.team.id) == SHADOW_READ_OFF
        assert shadow_read_enabled(self.team.id, "slack") is False

    def test_cached_settings_read_only_the_cache(self) -> None:
        sdk = self._flags(
            shadow_read=_flag_result({"kinds": ["slack"], "sample_percent": 10}),
            dual_write=_flag_result({"kinds": ["slack"]}),
        )

        with self.assertNumQueries(0):
            assert cached_shadow_read_settings(self.team.id) is None
        assert sdk.calls == []

    def test_cached_settings_return_a_warm_value(self) -> None:
        sdk = self._flags(
            shadow_read=_flag_result({"kinds": ["slack"], "sample_percent": 10}),
            dual_write=_flag_result({"kinds": ["github"]}),
        )
        dual_write_kinds(self.team.id)
        assert cached_shadow_read_settings(self.team.id) is None

        expected = ShadowReadSettings(kinds=frozenset({"slack"}), sample_percent=10)
        assert shadow_read_settings(self.team.id) == expected
        calls_after_warm_up = list(sdk.calls)

        with self.assertNumQueries(0):
            assert cached_shadow_read_settings(self.team.id) == expected
            assert shadow_read_settings(self.team.id) == expected
        assert sdk.calls == calls_after_warm_up

    @parameterized.expand(
        [
            ("raised_exception", RuntimeError("flag service down"), [{"key": SHADOW_READ_FLAG, "active": True}]),
            ("no_result_for_active_flag", None, [{"key": SHADOW_READ_FLAG, "active": True}]),
            ("no_result_definitions_not_loaded", None, None),
        ]
    )
    def test_failed_evaluation_reads_off_and_is_not_cached(
        self, _name: str, failure: Exception | None, definitions: list[dict[str, Any]] | None
    ) -> None:
        sdk = self._flags(
            shadow_read=[failure, _flag_result({"kinds": ["slack"]})],
            definitions=definitions,
        )
        errors_before = _flag_errors()

        with self.assertLogs(level="WARNING") as logs:
            assert shadow_read_settings(self.team.id) == SHADOW_READ_OFF
        assert _flag_errors() == errors_before + 1
        assert SHADOW_READ_FLAG in "\n".join(logs.output)
        assert "flag service down" not in "\n".join(logs.output)
        assert cached_shadow_read_settings(self.team.id) is None

        assert shadow_read_settings(self.team.id) == ShadowReadSettings(kinds=frozenset({"slack"}))
        assert sdk.evaluated_flags() == [SHADOW_READ_FLAG, SHADOW_READ_FLAG]

    @parameterized.expand(
        [
            ("flag_missing", []),
            ("only_the_dual_write_flag", [{"key": DUAL_WRITE_FLAG, "active": True}]),
            ("flag_deleted", [{"key": SHADOW_READ_FLAG, "active": True, "deleted": True}]),
            ("flag_disabled", [{"key": SHADOW_READ_FLAG, "active": False}]),
        ]
    )
    def test_undefined_flag_reads_off_and_is_cached(self, _name: str, definitions: list[dict[str, Any]]) -> None:
        sdk = self._flags(shadow_read=[None, _flag_result({"kinds": ["slack"]})], definitions=definitions)
        errors_before = _flag_errors()

        with self.assertNoLogs(level="WARNING"):
            assert shadow_read_settings(self.team.id) == SHADOW_READ_OFF
        assert cached_shadow_read_settings(self.team.id) == SHADOW_READ_OFF
        assert sdk.evaluated_flags() == [SHADOW_READ_FLAG]
        assert _flag_errors() == errors_before

    def test_disabled_sdk_reads_off_and_is_cached(self) -> None:
        assert rollout.posthoganalytics.setup().disabled

        with self.assertNoLogs(level="WARNING"):
            assert shadow_read_settings(self.team.id) == SHADOW_READ_OFF
        assert cached_shadow_read_settings(self.team.id) == SHADOW_READ_OFF

    def test_missing_team_reads_off(self) -> None:
        sdk = self._flags(shadow_read=_flag_result({"kinds": ["*"]}), dual_write=_flag_result({"kinds": ["*"]}))

        assert shadow_read_settings(MISSING_TEAM_ID) == SHADOW_READ_OFF
        assert shadow_read_enabled(MISSING_TEAM_ID, "slack") is False
        assert sdk.evaluations == []

    @parameterized.expand(
        [
            ("definitions_not_loaded", None, False),
            ("flag_missing", [], True),
            ("only_the_dual_write_flag", [{"key": DUAL_WRITE_FLAG, "active": True}], True),
            ("flag_deleted", [{"key": SHADOW_READ_FLAG, "active": True, "deleted": True}], True),
            ("flag_disabled", [{"key": SHADOW_READ_FLAG, "active": False}], True),
            ("flag_enabled", [{"key": SHADOW_READ_FLAG, "active": True}], False),
            (
                "flag_enabled_dual_write_disabled",
                [{"key": SHADOW_READ_FLAG, "active": True}, {"key": DUAL_WRITE_FLAG, "active": False}],
                False,
            ),
        ]
    )
    def test_off_everywhere_reads_the_local_definitions(
        self, _name: str, definitions: list[dict[str, Any]] | None, expected: bool
    ) -> None:
        sdk = self._flags(definitions=definitions)

        with self.assertNumQueries(0):
            assert shadow_read_off_everywhere() is expected
        assert sdk.evaluations == []

    def test_off_everywhere_is_false_when_the_definitions_fail(self) -> None:
        sdk = self._flags()
        sdk.definitions_error = RuntimeError("boom")

        with self.assertLogs(level="WARNING"):
            assert shadow_read_off_everywhere() is False

    @parameterized.expand(
        [
            ("raised_exception", RuntimeError("flag service down"), [{"key": SHADOW_READ_FLAG, "active": True}]),
            ("no_result_for_active_flag", None, [{"key": SHADOW_READ_FLAG, "active": True}]),
            ("no_result_definitions_not_loaded", None, None),
        ]
    )
    def test_fresh_settings_raise_on_a_failed_evaluation(
        self, _name: str, failure: Exception | None, definitions: list[dict[str, Any]] | None
    ) -> None:
        self._flags(shadow_read=failure, definitions=definitions)

        with self.assertRaises(RolloutUnavailable) as raised:
            fresh_shadow_read_settings(self.team.id)

        assert raised.exception.team_id == self.team.id
        assert cached_shadow_read_settings(self.team.id) is None

    def test_fresh_settings_read_past_the_cache(self) -> None:
        self._flags(shadow_read=[_flag_result({"kinds": ["slack"]}), _flag_result(enabled=False)])
        assert shadow_read_settings(self.team.id) == ShadowReadSettings(kinds=frozenset({"slack"}))

        assert fresh_shadow_read_settings(self.team.id) == SHADOW_READ_OFF
        assert shadow_read_settings(self.team.id) == SHADOW_READ_OFF
        assert fresh_shadow_read_settings(MISSING_TEAM_ID) == SHADOW_READ_OFF

    @parameterized.expand(
        [
            ("definitions_not_loaded", None, None),
            ("flag_missing", [], frozenset()),
            ("flag_disabled", [{"key": SHADOW_READ_FLAG, "active": False}], frozenset()),
            (
                "flag_deleted",
                [
                    {
                        "key": SHADOW_READ_FLAG,
                        "active": True,
                        "deleted": True,
                        "filters": {"payloads": {"true": {"kinds": ["slack"]}}},
                    }
                ],
                frozenset(),
            ),
            ("no_payload", [{"key": SHADOW_READ_FLAG, "active": True}], frozenset()),
            (
                "payloads_of_two_variants",
                [
                    {
                        "key": SHADOW_READ_FLAG,
                        "active": True,
                        "filters": {
                            "payloads": {
                                "a": '{"kinds": ["slack"], "sample_percent": 5}',
                                "b": {"kinds": ["github"]},
                                "c": {"kinds": "malformed"},
                            }
                        },
                    }
                ],
                frozenset({"slack", "github"}),
            ),
            (
                "every_kind",
                [{"key": SHADOW_READ_FLAG, "active": True, "filters": {"payloads": {"true": {"kinds": ["*"]}}}}],
                frozenset({ALL_KINDS}),
            ),
            (
                "only_the_dual_write_flag_names_the_kind",
                [{"key": DUAL_WRITE_FLAG, "active": True, "filters": {"payloads": {"true": {"kinds": ["slack"]}}}}],
                frozenset(),
            ),
        ]
    )
    def test_payload_kinds_read_the_local_definitions(
        self, _name: str, definitions: list[dict[str, Any]] | None, expected: frozenset[str] | None
    ) -> None:
        # No evaluation result is left, so an evaluation would raise.
        self._flags(shadow_read=[], definitions=definitions)

        with self.assertNumQueries(0):
            assert shadow_read_payload_kinds() == expected

    @parameterized.expand(
        [
            (flag, region, expected_region)
            for flag in (DUAL_WRITE_FLAG, SHADOW_READ_FLAG)
            for region, expected_region in (("US", "US"), ("EU", "EU"), (None, None), ("", None))
        ]
    )
    def test_evaluation_carries_the_region(self, flag: str, region: str | None, expected_region: str | None) -> None:
        sdk = self._flags(shadow_read=_flag_result({"kinds": ["slack"]}), dual_write=_flag_result({"kinds": ["slack"]}))

        with override_settings(CLOUD_DEPLOYMENT=region):
            if flag == DUAL_WRITE_FLAG:
                dual_write_kinds(self.team.id)
            else:
                shadow_read_settings(self.team.id)

        expected_properties = {"team_id": str(self.team.id)}
        if expected_region is not None:
            expected_properties["region"] = expected_region
        assert sdk.evaluations == [
            _Evaluation(
                flag=flag,
                distinct_id=str(self.team.uuid),
                groups={"organization": str(self.team.organization_id), "project": str(self.team.id)},
                person_properties=expected_properties,
            )
        ]

    def test_flags_have_separate_caches(self) -> None:
        sdk = self._flags(
            shadow_read=_flag_result({"kinds": ["github"]}), dual_write=_flag_result({"kinds": ["slack"]})
        )

        assert dual_write_kinds(self.team.id) == frozenset({"slack"})
        assert shadow_read_settings(self.team.id) == ShadowReadSettings(kinds=frozenset({"github"}))
        assert dual_write_kinds(self.team.id) == frozenset({"slack"})
        assert sdk.evaluated_flags() == [DUAL_WRITE_FLAG, SHADOW_READ_FLAG]

    def test_reset_caches_clears_both_flags(self) -> None:
        self._flags(shadow_read=_flag_result({"kinds": ["slack"]}), dual_write=_flag_result({"kinds": ["slack"]}))
        shadow_read_settings(self.team.id)
        dual_write_kinds(self.team.id)

        reset_caches()

        assert cached_shadow_read_settings(self.team.id) is None
        assert rollout._cache.get(self.team.id) is None


class TestShadowReadSettings(SimpleTestCase):
    @parameterized.expand([("zero", 0), ("negative", -1), ("above_maximum", 101)])
    def test_refuses_a_sample_percent_out_of_range(self, _name: str, sample_percent: int) -> None:
        with self.assertRaises(ValueError):
            ShadowReadSettings(kinds=frozenset({"slack"}), sample_percent=sample_percent)

    @parameterized.expand(
        [
            ("listed_kind", frozenset({"slack"}), "slack", True),
            ("unlisted_kind", frozenset({"slack"}), "github", False),
            ("wildcard", frozenset({ALL_KINDS}), "github", True),
            ("no_kinds", frozenset(), "slack", False),
        ]
    )
    def test_includes(self, _name: str, kinds: frozenset[str], kind: str, expected: bool) -> None:
        assert ShadowReadSettings(kinds=kinds).includes(kind) is expected


class TestExpiringKinds(SimpleTestCase):
    def test_evicts_oldest_entry_at_max_entries(self) -> None:
        cache = rollout._ExpiringKinds(max_entries=2, clock=_FakeClock())
        cache.put(1, frozenset({"slack"}))
        cache.put(2, frozenset({"github"}))
        cache.put(1, frozenset({"hubspot"}))
        cache.put(3, frozenset({"linear"}))

        assert cache.get(1) == frozenset({"hubspot"})
        assert cache.get(2) is None
        assert cache.get(3) == frozenset({"linear"})

    @parameterized.expand(
        [
            ("dual_write_cache", lambda: rollout._cache),
            ("shadow_read_cache", lambda: rollout._shadow_read_cache),
            ("new_cache", lambda: rollout._ExpiringKinds(clock=_FakeClock())),
        ]
    )
    def test_fork_child_does_not_wait_for_a_lock_held_at_the_fork(
        self, _name: str, cache_factory: Callable[[], Any]
    ) -> None:
        cache = cache_factory()
        held_lock = cache._lock
        held_lock.acquire()
        self.addCleanup(held_lock.release)

        rollout._reset_cache_locks_after_fork()

        done = threading.Event()

        def read_and_write() -> None:
            cache.put(MISSING_TEAM_ID, frozenset({"slack"}))
            cache.get(MISSING_TEAM_ID)
            cache.clear()
            done.set()

        threading.Thread(target=read_and_write, daemon=True).start()
        assert done.wait(timeout=5)
