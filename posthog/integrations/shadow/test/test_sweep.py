import io
import math
from collections.abc import Callable, MutableMapping
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from typing import Any, cast

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, override_settings

import requests
from celery.exceptions import Retry
from parameterized import parameterized
from posthoganalytics import FeatureFlagResult
from prometheus_client import REGISTRY
from structlog.testing import capture_logs

from posthog.integrations import rollout
from posthog.integrations.backend.fake_backend import FakeBackend
from posthog.integrations.backend.protocol import KindScope, RowScope, SourceRows, StorageBackend
from posthog.integrations.backend.service_transport import IntegrationKindForbidden, IntegrationServiceUnavailable
from posthog.integrations.contracts import FrozenIntegrationRecord
from posthog.integrations.references import IntegrationReference
from posthog.integrations.shadow import sweep
from posthog.integrations.shadow.outcomes import ShadowOutcome
from posthog.integrations.shadow.sweep import (
    MAX_PAGE_ROWS,
    MAX_RETRIES,
    MAX_ROWS_PER_SECOND,
    MIN_ROWS_PER_SECOND,
    PageResult,
    StopReason,
    last_row_id,
    page_rows,
    run_page,
)
from posthog.models import Team
from posthog.models.integration import Integration

READS = "integrations_shadow_read_total"
URL = "http://credentials-service.test"
EVERY_OUTCOME = [outcome.value for outcome in ShadowOutcome]


def _sample(kind: str, outcome: str) -> float:
    return REGISTRY.get_sample_value(READS, {"kind": kind, "outcome": outcome}) or 0.0


def _samples(kind: str) -> dict[str, float]:
    return {outcome: _sample(kind, outcome) for outcome in EVERY_OUTCOME}


def _shadow_definition(kinds: list[str]) -> dict[str, Any]:
    return {"key": rollout.SHADOW_READ_FLAG, "active": True, "filters": {"payloads": {"true": {"kinds": kinds}}}}


def _flag(key: str, payload: Any) -> FeatureFlagResult:
    return FeatureFlagResult(key=key, enabled=payload is not None, variant=None, payload=payload, reason=None)


# Moves only when the code under test sleeps.
class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _RecordingBackend:
    def __init__(self, backend: StorageBackend) -> None:
        self.backend = backend
        self.calls: list[tuple[int, int]] = []
        self.scopes: list[RowScope] = []
        self.error: Exception | None = None
        self.on_get: Callable[[], None] | None = None

    def get(self, scope: RowScope, *, team_id: int, id: int) -> Any:
        self.calls.append((team_id, id))
        self.scopes.append(scope)
        if self.on_get is not None:
            self.on_get()
        if self.error is not None:
            raise self.error
        return self.backend.get(scope, team_id=team_id, id=id)


@override_settings(CREDENTIALS_SERVICE_URL=URL)
class TestShadowReadSweep(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        rollout.reset_caches()
        self.addCleanup(rollout.reset_caches)
        # A payload by flag key, and an override by flag key and team id. An exception fails the evaluation.
        self.payloads: dict[str, Any] = {
            rollout.SHADOW_READ_FLAG: {"kinds": ["slack", "stripe"], "sample_percent": 1},
            rollout.DUAL_WRITE_FLAG: {"kinds": ["*"]},
        }
        self.team_payloads: dict[tuple[str, int], Any] = {}
        self.definitions: list[dict[str, Any]] | None = None
        for name, value in (
            ("setup", MagicMock(return_value=MagicMock(disabled=False))),
            ("get_feature_flag_result", self._evaluate),
            ("feature_flag_definitions", MagicMock(side_effect=lambda: self.definitions)),
        ):
            self.enterContext(patch.object(rollout.posthoganalytics, name, value))
        self.fake = FakeBackend()
        self.shadow = _RecordingBackend(self.fake)
        self.clock = _Clock()

    def _evaluate(self, key: str, distinct_id: str, **_kwargs: Any) -> FeatureFlagResult | None:
        team_id = Team.objects.only("id").get(uuid=distinct_id).id
        payload = self.team_payloads.get((key, team_id), self.payloads[key])
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, _NoResult):
            return None
        return _flag(key, payload)

    def _row(
        self,
        external_id: str,
        *,
        team: Team | None = None,
        kind: str = "slack",
        config: dict[str, Any] | None = None,
        sensitive_config: dict[str, Any] | None = None,
        mirror: dict[str, Any] | None = None,
    ) -> Integration:
        row = Integration._base_manager.create(
            team=team or self.team,
            kind=kind,
            integration_id=external_id,
            config=config or {},
            sensitive_config={"access_token": f"token-{external_id}"} if sensitive_config is None else sensitive_config,
        )
        row = Integration._base_manager.get(id=row.id)
        if mirror is not None:
            self._mirror(row, **mirror)
        return row

    def _mirror(self, row: Integration, **changes: Any) -> None:
        record = FrozenIntegrationRecord(
            id=row.id,
            reference=str(IntegrationReference.from_legacy_id(row.id)),
            team_id=row.team_id,
            kind=row.kind,
            integration_id=row.integration_id,
            config=dict(row.config),
            sensitive_config=dict(row.sensitive_config),
            errors=row.errors or "",
            created_at=row.created_at,
            created_by_id=row.created_by_id,
            auth_type=row.auth_type,
            display_name=row.display_name,
        )
        self.fake._rows[row.id] = replace(record, **changes)

    def _page(self, *, rows_per_second: float = MAX_ROWS_PER_SECOND) -> PageResult:
        return run_page(
            kind="slack",
            team_id=None,
            rows_per_second=rows_per_second,
            after_id=0,
            max_id=last_row_id("slack", None) or 0,
            shadow_factory=lambda: cast(StorageBackend, self.shadow),
            clock=self.clock,
            sleep=self.clock.sleep,
        )

    def _run_chain(
        self, *, retries: int = 0, before_next_page: Callable[[], None] | None = None, **kwargs: Any
    ) -> tuple[list[dict[str, Any]], list[MutableMapping[str, Any]]]:
        task = sweep.shadow_read_sweep_page
        enqueued: list[dict[str, Any]] = []
        pending = [kwargs]
        injected = partial(
            run_page,
            shadow_factory=lambda: cast(StorageBackend, self.shadow),
            clock=self.clock,
            sleep=self.clock.sleep,
        )
        with (
            patch.object(sweep, "run_page", injected),
            patch.object(task, "apply_async", side_effect=lambda kwargs, countdown: pending.append(kwargs)),
            capture_logs() as logs,
        ):
            while pending:
                page = pending.pop()
                if page is not kwargs:
                    enqueued.append(page)
                    if before_next_page is not None:
                        before_next_page()
                task.apply(kwargs=page, retries=retries, throw=True)
        return enqueued, logs

    @staticmethod
    def _finished(logs: list[MutableMapping[str, Any]]) -> MutableMapping[str, Any]:
        [event] = [event for event in logs if event["event"] == "integrations_shadow_sweep_finished"]
        return event

    @parameterized.expand(
        [
            ("match", {}, None, None, "match", 1),
            ("mismatch", {"errors": "TOKEN_EXPIRED"}, None, None, "mismatch", 1),
            ("missing_in_service", None, None, None, "missing_in_service", 1),
            ("unreadable", {"sensitive_config": "raw"}, None, None, "unreadable", 1),
            ("excluded_lossy_number", {}, {"n": 2**53 + 1}, None, "excluded_lossy_number", 0),
            ("forbidden", {}, None, IntegrationKindForbidden("no policy"), "forbidden", 1),
            ("unavailable", {}, None, IntegrationServiceUnavailable("down", "503"), "unavailable", 1),
            ("timeout", {}, None, requests.Timeout(), "unavailable", 1),
            ("other_service_error", {}, None, RuntimeError("boom"), "error", 1),
        ]
    )
    def test_each_compare_outcome_counts_once_per_row(
        self,
        _name: str,
        mirror: dict[str, Any] | None,
        config: dict[str, Any] | None,
        error: Exception | None,
        outcome: str,
        service_calls: int,
    ) -> None:
        # A value that still looks like ciphertext after the decrypt is a secret Django cannot read.
        sensitive_config = {"access_token": "gAAAAAnot-decryptable"} if outcome == "unreadable" else None
        rows = [self._row(f"T{n}", config=config, sensitive_config=sensitive_config, mirror=mirror) for n in range(2)]
        self.shadow.error = error
        before = _samples("slack")

        result = self._page()

        after = _samples("slack")
        changed = {key: after[key] - before[key] for key in after if after[key] != before[key]}
        assert changed == {outcome: 2}
        assert result.outcomes == {outcome: 2}
        assert len(self.shadow.calls) == service_calls * len(rows)
        assert (result.stop, result.last_id) == (None, rows[-1].id)

    def test_a_mismatch_log_names_the_differing_keys_and_never_a_value(self) -> None:
        row = self._row("T1", config={"channel": "ours-value"}, mirror={"config": {"channel": "their-value"}})

        with capture_logs() as logs:
            self._page()

        [event] = [event for event in logs if event["event"] == "integrations_shadow_read_differs"]
        assert (event["outcome"], event["legacy_ids"], event["kind"], event["operation"]) == (
            "mismatch",
            [row.id],
            "slack",
            "sweep",
        )
        assert "channel" in str(event["fields"])
        assert "ours-value" not in str(event) and "their-value" not in str(event)

    def test_a_warehouse_source_row_is_compared_with_its_real_kind(self) -> None:
        source = self._row(
            "acct_1",
            kind="stripe",
            config={"auth_type": "token", "warehouse_source_type": "Stripe"},
            sensitive_config={"api_key": "secret"},
            mirror={},
        )
        before = _sample("stripe", "match")

        enqueued, logs = self._run_chain(kind="stripe")

        assert self.shadow.calls == [(self.team.id, source.id)]
        assert self.shadow.scopes == [RowScope(kinds=(KindScope(kind="stripe"),), source_rows=SourceRows.INCLUDE)]
        assert _sample("stripe", "match") - before == 1
        assert self._finished(logs)["outcomes"] == {"match": 1}
        assert len(enqueued) == 1

    @parameterized.expand(
        [
            # rows, rows per second, total sleep within the page, delay before the next page
            ("one_row_per_second", 5, 1.0, 4.0, 1.0),
            ("fractional_rate", 4, 2.5, 1.2, 0.4),
            ("rate_above_the_row_count", 3, 10.0, 0.2, 0.1),
            ("one_row", 1, 0.5, 0.0, 2.0),
        ]
    )
    def test_the_page_holds_the_rate(
        self, _name: str, rows: int, rows_per_second: float, total_sleep: float, next_page_delay: float
    ) -> None:
        for n in range(rows):
            self._row(f"T{n}", mirror={})

        result = self._page(rows_per_second=rows_per_second)

        assert len(self.shadow.calls) == rows
        assert math.isclose(sum(self.clock.sleeps), total_sleep)
        assert math.isclose(result.next_page_delay, next_page_delay)

    def test_a_slow_service_adds_no_sleep(self) -> None:
        for n in range(3):
            self._row(f"T{n}", mirror={})

        def slow_service() -> None:
            self.clock.now += 2.0

        self.shadow.on_get = slow_service

        result = self._page(rows_per_second=1.0)

        assert (self.clock.sleeps, result.next_page_delay) == ([], 0.0)

    def test_a_slow_compare_does_not_let_the_next_compares_burst(self) -> None:
        for n in range(4):
            self._row(f"T{n}", mirror={})
        starts: list[float] = []

        def first_call_is_slow() -> None:
            starts.append(self.clock.now)
            if len(starts) == 1:
                self.clock.now += 2.0

        self.shadow.on_get = first_call_is_slow

        result = self._page(rows_per_second=1.0)

        assert starts == [1_000.0, 1_002.0, 1_003.0, 1_004.0]
        assert math.isclose(result.next_page_delay, 1.0)

    def test_rows_that_are_not_compared_still_push_the_next_page_back(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        self.team_payloads[(rollout.SHADOW_READ_FLAG, other_team.id)] = {"kinds": ["github"]}
        self.team_payloads[(rollout.DUAL_WRITE_FLAG, self.team.id)] = {"kinds": ["github"]}
        self._row("O1", team=other_team, mirror={})
        self._row("T1", mirror={})
        self._row("O2", team=other_team, mirror={})

        result = self._page(rows_per_second=2.0)

        assert (self.shadow.calls, self.clock.sleeps) == ([], [])
        assert (result.not_enrolled, result.outcomes) == (2, {"dual_write_off": 1})
        assert math.isclose(result.next_page_delay, 1.5)

    def test_rows_created_after_the_sweep_started_are_not_swept(self) -> None:
        first, second = self._row("T1", mirror={}), self._row("T2", mirror={})

        created: list[Integration] = []

        def create_a_row() -> None:
            if not created:
                created.append(self._row("N1", mirror={}))

        # 0.1 rows a second gives pages of 2 rows. A new row arrives before the second page.
        enqueued, logs = self._run_chain(kind="slack", rows_per_second=0.1, before_next_page=create_a_row)

        assert self.shadow.calls == [(self.team.id, first.id), (self.team.id, second.id)]
        assert {page["max_id"] for page in enqueued} == {second.id}
        assert self._finished(logs)["stop"] == "complete"

    @parameterized.expand(
        [
            ("off_everywhere", [], None, False),
            ("payloads_lack_the_kind", [_shadow_definition(["github"])], None, False),
            ("team_flag_lacks_the_kind", None, {"kinds": ["github"]}, True),
            ("team_flag_off", None, None, True),
        ]
    )
    def test_a_flag_off_at_run_time_stops_the_chain_without_a_count(
        self,
        _name: str,
        definitions: list[dict[str, Any]] | None,
        team_payload: Any,
        team: bool,
    ) -> None:
        self._row("T1", mirror={})
        self.definitions = definitions
        if team:
            self.team_payloads[(rollout.SHADOW_READ_FLAG, self.team.id)] = team_payload
        before = _samples("slack")

        enqueued, logs = self._run_chain(kind="slack", team_id=self.team.id if team else None)

        assert (self.shadow.calls, enqueued, _samples("slack")) == ([], [], before)
        finished = self._finished(logs)
        expected_stop = StopReason.TEAM_NOT_ENROLLED if team else StopReason.FLAG_OFF
        assert (finished["stop"], finished["outcomes"], finished["pages"]) == (expected_stop.value, {}, 0)

    def test_a_kind_removed_between_pages_stops_the_next_page(self) -> None:
        first_page = [self._row("T1", mirror={}), self._row("T2", mirror={})]
        self._row("T3", mirror={})
        self.definitions = [_shadow_definition(["slack"])]

        def remove_the_kind() -> None:
            self.definitions = [_shadow_definition(["github"])]

        # 0.1 rows a second gives pages of 2 rows.
        enqueued, logs = self._run_chain(kind="slack", rows_per_second=0.1, before_next_page=remove_the_kind)

        assert (self.shadow.calls, len(enqueued)) == ([(self.team.id, row.id) for row in first_page], 1)
        finished = self._finished(logs)
        assert (finished["stop"], finished["outcomes"], finished["pages"]) == ("flag_off", {"match": 2}, 1)

    @parameterized.expand(
        [
            ("shadow_flag_raises", rollout.SHADOW_READ_FLAG, RuntimeError("flags down")),
            ("shadow_flag_has_no_result", rollout.SHADOW_READ_FLAG, None),
            ("dual_write_flag_raises", rollout.DUAL_WRITE_FLAG, RuntimeError("flags down")),
        ]
    )
    def test_a_failed_flag_evaluation_retries_the_page_and_reads_no_row_as_off(
        self, _name: str, flag: str, failure: Exception | None
    ) -> None:
        self._row("T1", mirror={})
        other_team = Team.objects.create(organization=self.organization, name="Other")
        self._row("O1", team=other_team, mirror={})
        # `None` with active loaded definitions is a failed evaluation, not a missing flag.
        self.definitions = [
            _shadow_definition(["slack"]),
            {"key": rollout.DUAL_WRITE_FLAG, "active": True},
        ]
        self.team_payloads[(flag, other_team.id)] = failure if failure is not None else _NoResult()
        before = _samples("slack")
        task = sweep.shadow_read_sweep_page

        retried_pages: list[dict[str, Any]] = []

        def retry(*, kwargs: dict[str, Any], countdown: float) -> Retry:
            retried_pages.append(kwargs)
            return Retry()

        with patch.object(task, "retry", retry), self.assertRaises(Retry):
            self._run_chain(kind="slack")

        assert (self.shadow.calls, _samples("slack")) == ([], before)
        [retried] = retried_pages
        assert (retried["max_id"], bool(retried["sweep_id"])) == (last_row_id("slack", None), True)

        enqueued, logs = self._run_chain(kind="slack", retries=MAX_RETRIES)

        assert (self.shadow.calls, enqueued, _samples("slack")) == ([], [], before)
        assert self._finished(logs)["stop"] == "flag_unavailable"

    @parameterized.expand([("every_team", False), ("one_team", True)])
    def test_only_rows_of_enrolled_teams_are_compared(self, _name: str, one_team: bool) -> None:
        shadow_off = Team.objects.create(organization=self.organization, name="Shadow off")
        dual_write_off = Team.objects.create(organization=self.organization, name="Dual write off")
        self.team_payloads[(rollout.SHADOW_READ_FLAG, shadow_off.id)] = {"kinds": ["github"]}
        self.team_payloads[(rollout.DUAL_WRITE_FLAG, dual_write_off.id)] = {"kinds": ["github"]}
        # Interleaved ids, so each page of two rows holds rows of more than one team.
        enrolled = []
        for n in range(3):
            enrolled.append(self._row(f"T{n}", mirror={}))
            self._row(f"S{n}", team=shadow_off, mirror={})
            self._row(f"D{n}", team=dual_write_off, mirror={})
        before = _samples("slack")

        # 0.1 rows a second gives pages of 2 rows, so the sweep runs through several pages.
        enqueued, logs = self._run_chain(kind="slack", team_id=self.team.id if one_team else None, rows_per_second=0.1)

        after = _samples("slack")
        changed = {key: after[key] - before[key] for key in after if after[key] != before[key]}
        assert self.shadow.calls == [(self.team.id, row.id) for row in enrolled]
        finished = self._finished(logs)
        coverage = (finished["compared"], finished["not_compared"], finished["full_coverage"])
        if one_team:
            assert changed == {"match": 3}
            assert (finished["outcomes"], finished["not_enrolled"], finished["pages"]) == ({"match": 3}, 0, 2)
            assert coverage == (3, 0, True)
        else:
            assert changed == {"match": 3, "dual_write_off": 3}
            assert (finished["outcomes"], finished["not_enrolled"], finished["pages"]) == (
                {"dual_write_off": 3, "match": 3},
                3,
                5,
            )
            assert coverage == (3, 3, False)
        assert finished["stop"] == "complete"
        assert finished["sweep_id"] and {page["sweep_id"] for page in enqueued} == {finished["sweep_id"]}
        assert [page["after_id"] for page in enqueued] == sorted(page["after_id"] for page in enqueued)

    @parameterized.expand([("deleted",), ("moved_to_another_team",)])
    def test_a_row_deleted_or_moved_during_the_page_is_skipped(self, change: str) -> None:
        kept, changed = self._row("T1", mirror={}), self._row("T2", mirror={})
        other_team = Team.objects.create(organization=self.organization, name="Other")

        def change_the_next_row() -> None:
            rows = Integration._base_manager.filter(id=changed.id)
            if change == "deleted":
                rows.delete()
            else:
                rows.update(team_id=other_team.id)

        self.shadow.on_get = change_the_next_row

        result = self._page()

        assert (self.shadow.calls, result.outcomes, result.gone) == ([(self.team.id, kept.id)], {"match": 1}, 1)

    def test_without_a_service_url_the_task_does_nothing(self) -> None:
        self._row("T1", mirror={})

        with self.settings(CREDENTIALS_SERVICE_URL=""):
            enqueued, logs = self._run_chain(kind="slack")

        assert (self.shadow.calls, enqueued, self._finished(logs)["stop"]) == ([], [], "unconfigured")


# Makes the fake SDK answer None for one team.
class _NoResult:
    pass


class TestShadowReadSweepCommand(SimpleTestCase):
    def _call(self, *arguments: str) -> tuple[list[dict[str, Any]], str]:
        stdout = io.StringIO()
        # The kwargs of each task message that the command sends to the broker.
        sent: list[dict[str, Any]] = []

        def apply_async(*, kwargs: dict[str, Any]) -> SimpleNamespace:
            sent.append(kwargs)
            return SimpleNamespace(id="task-1")

        with (
            override_settings(CREDENTIALS_SERVICE_URL=URL),
            patch.object(sweep.shadow_read_sweep_page, "apply_async", apply_async),
        ):
            call_command("shadow_read_integrations", *arguments, stdout=stdout)
        return sent, stdout.getvalue()

    @parameterized.expand(
        [
            ("missing_kind", [], "--kind"),
            ("every_kind", ["--kind", "*"], "refuses '*'"),
            ("unknown_kind", ["--kind", "not-a-kind"], "not a known integration kind"),
            ("zero_rate", ["--kind", "slack", "--rows-per-second", "0"], "from 0.1 to 100"),
            ("negative_rate", ["--kind", "slack", "--rows-per-second", "-1"], "from 0.1 to 100"),
            ("rate_below_the_minimum", ["--kind", "slack", "--rows-per-second", "0.09"], "from 0.1 to 100"),
            ("tiny_rate", ["--kind", "slack", "--rows-per-second", "1e-320"], "from 0.1 to 100"),
            ("rate_above_the_maximum", ["--kind", "slack", "--rows-per-second", "100.5"], "from 0.1 to 100"),
            ("huge_rate", ["--kind", "slack", "--rows-per-second", "1e308"], "from 0.1 to 100"),
            ("infinite_rate", ["--kind", "slack", "--rows-per-second", "inf"], "from 0.1 to 100"),
            ("nan_rate", ["--kind", "slack", "--rows-per-second", "nan"], "from 0.1 to 100"),
        ]
    )
    def test_refuses_invalid_arguments(self, _name: str, arguments: list[str], message: str) -> None:
        with self.assertRaises(CommandError) as raised:
            self._call(*arguments)

        assert message in str(raised.exception)

    def test_refuses_without_a_service_url(self) -> None:
        with override_settings(CREDENTIALS_SERVICE_URL=""), self.assertRaises(CommandError) as raised:
            call_command("shadow_read_integrations", "--kind", "slack")

        assert "CREDENTIALS_SERVICE_URL" in str(raised.exception)

    @parameterized.expand(
        [
            ("defaults", [], {"kind": "slack", "team_id": None, "rows_per_second": 5.0}),
            (
                "team_and_rate",
                ["--team", "7", "--rows-per-second", "0.5"],
                {"kind": "slack", "team_id": 7, "rows_per_second": 0.5},
            ),
            ("minimum_rate", ["--rows-per-second", "0.1"], {"kind": "slack", "team_id": None, "rows_per_second": 0.1}),
            (
                "maximum_rate",
                ["--rows-per-second", "100"],
                {"kind": "slack", "team_id": None, "rows_per_second": 100.0},
            ),
        ]
    )
    def test_enqueues_the_first_page_and_prints_the_task_id(
        self, _name: str, arguments: list[str], kwargs: dict[str, Any]
    ) -> None:
        sent, output = self._call("--kind", "slack", *arguments)

        assert sent == [kwargs]
        assert "task-1" in output


class TestPageRows(SimpleTestCase):
    @parameterized.expand(
        [
            ("default_rate", 5.0, MAX_PAGE_ROWS),
            ("one_row_a_second", 1.0, 20),
            ("half_a_row_a_second", 0.5, 10),
            ("minimum_rate", MIN_ROWS_PER_SECOND, 2),
            ("maximum_rate", MAX_ROWS_PER_SECOND, MAX_PAGE_ROWS),
        ]
    )
    def test_a_page_holds_at_most_page_seconds_of_rows(self, _name: str, rows_per_second: float, rows: int) -> None:
        assert page_rows(rows_per_second) == rows
