import tempfile
from collections.abc import Callable
from dataclasses import replace
from typing import Any, cast

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext

import requests
from parameterized import parameterized
from posthoganalytics import FeatureFlagResult
from prometheus_client import REGISTRY
from structlog.testing import capture_logs

from posthog.integrations import IntegrationManager, rollout
from posthog.integrations.backend import (
    DjangoBackend,
    ShadowReadBackend,
    configured_backend,
    database_read_aliases,
    service_backend as service_backend_module,
    shadow_backend,
    use_backend,
)
from posthog.integrations.backend.fake_backend import FakeBackend
from posthog.integrations.backend.protocol import (
    KindScope,
    NewIntegration,
    RowFilter,
    RowScope,
    SourceRows,
    StorageBackend,
)
from posthog.integrations.backend.service_backend import ServiceBackend, ServiceRowLimitExceeded
from posthog.integrations.backend.shadow_backend import MAX_TEAM_ROWS, shadow_service_backend
from posthog.integrations.contracts import (
    CrossTeamFilter,
    FrozenIntegrationRecord,
    IntegrationNotFound,
    IntegrationPatch,
)
from posthog.integrations.enums import AuthType
from posthog.integrations.references import IntegrationReference
from posthog.integrations.shadow.outcomes import ShadowOutcome
from posthog.integrations.shadow.sampler import RowLimiter
from posthog.integrations.shadow.worker import ShadowWorker
from posthog.integrations.test.credentials_service_stub import CredentialsServiceStub, response, write_signing_key
from posthog.models import Team
from posthog.models.integration import ANY, Integration

READS = "integrations_shadow_read_total"
URL = "http://credentials-service.test"
SLACK = RowScope(kinds=(KindScope(kind="slack"),))
SLACK_AND_GITHUB = RowScope(kinds=(KindScope(kind="slack"), KindScope(kind="github")))
EVERY_KIND = RowScope(kinds=None)
SLACK_WITH_SOURCE_ROWS = RowScope(kinds=(KindScope(kind="slack"),), source_rows=SourceRows.INCLUDE)
SHADOW_FLAG_DEFINITION = {"key": rollout.SHADOW_READ_FLAG, "active": True, "deleted": False, "filters": {}}


def _sample(kind: str, outcome: str) -> float:
    return REGISTRY.get_sample_value(READS, {"kind": kind, "outcome": outcome}) or 0.0


def _total(kind: str) -> float:
    return sum(_sample(kind, outcome.value) for outcome in ShadowOutcome)


def _get_missing_by_external_id(backend: ShadowReadBackend, team_id: int, row_id: int) -> None:
    try:
        backend.get_by_external_id(SLACK, external_id="T1", id=row_id + 1000)
    except IntegrationNotFound:
        return
    raise AssertionError("Django found a row that does not exist")


def _flag(key: str, payload: Any) -> FeatureFlagResult | None:
    if payload is None:
        return FeatureFlagResult(key=key, enabled=False, variant=None, payload=None, reason=None)
    return FeatureFlagResult(key=key, enabled=True, variant=None, payload=payload, reason=None)


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class _RecordingBackend:
    """Sends every call to `backend` and keeps the name and the positional arguments of each method that ran."""

    def __init__(self, backend: StorageBackend) -> None:
        self.backend = backend
        self.calls: list[str] = []
        self.arguments: list[tuple[Any, ...]] = []
        self.error: Exception | None = None

    def __getattr__(self, name: str) -> Any:
        method = getattr(self.backend, name)

        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            self.arguments.append(args)
            if self.error is not None:
                raise self.error
            return method(*args, **kwargs)

        return call


class _CannedSession:
    """Answers the first request with `answer`, or raises it, and keeps the timeout of each request."""

    def __init__(self, answer: requests.Response | Exception) -> None:
        self.answer = answer
        self.timeouts: list[float | None] = []

    def request(self, *args: Any, timeout: float | None = None, **kwargs: Any) -> requests.Response:
        self.timeouts.append(timeout)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class _FailingSession:
    def __init__(self) -> None:
        self.calls = 0

    def request(self, *args: Any, **kwargs: Any) -> requests.Response:
        self.calls += 1
        raise AssertionError("The shadow read sent a request")


class _ShadowTestBase(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        rollout.reset_caches()
        self.addCleanup(rollout.reset_caches)
        self.payloads: dict[str, Any] = {
            rollout.SHADOW_READ_FLAG: {"kinds": ["slack", "github", "stripe"]},
            rollout.DUAL_WRITE_FLAG: {"kinds": ["*"]},
        }
        self.definitions: list[dict[str, Any]] | None = None
        self.flag_evaluations: list[str] = []

        def evaluate(key: str, *_args: Any, **_kwargs: Any) -> FeatureFlagResult | None:
            self.flag_evaluations.append(key)
            return _flag(key, self.payloads[key])

        for name, value in (
            ("setup", MagicMock(return_value=MagicMock(disabled=False))),
            ("get_feature_flag_result", evaluate),
            ("feature_flag_definitions", MagicMock(side_effect=lambda: self.definitions)),
        ):
            self.enterContext(patch.object(rollout.posthoganalytics, name, value))
        self.clock = _Clock()
        self.rand_value = 0.0
        self.worker = ShadowWorker(autostart=False)
        self.factory_calls = 0

    def _wrapper(self, shadow: StorageBackend) -> ShadowReadBackend:
        def factory() -> StorageBackend:
            self.factory_calls += 1
            return shadow

        return ShadowReadBackend(
            DjangoBackend(), factory, worker=self.worker, clock=self.clock, rand=lambda: self.rand_value
        )

    def _row(
        self,
        external_id: str,
        *,
        kind: str = "slack",
        config: dict[str, Any] | None = None,
        sensitive_config: dict[str, Any] | None = None,
        team: Team | None = None,
    ) -> Integration:
        row = Integration.objects._with_auth(ANY).create(
            team=team or self.team,
            kind=kind,
            integration_id=external_id,
            config=config or {},
            sensitive_config={"access_token": f"token-{external_id}"} if sensitive_config is None else sensitive_config,
        )
        return Integration._base_manager.get(id=row.id)

    def _mirror(self, fake: FakeBackend, row: Integration, **changes: Any) -> None:
        # The fake must hold the row with the Django id and `created_at`, which `FakeBackend.seed` does not keep.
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
        fake._rows[row.id] = replace(record, **changes)

    def _prime_shadow_cache(self, kinds: list[str]) -> None:
        self.payloads[rollout.SHADOW_READ_FLAG] = {"kinds": kinds}
        rollout.shadow_read_settings(self.team.id)
        self.flag_evaluations.clear()

    def _patch_team_payloads(self, team_payloads: dict[tuple[str, int], Any]) -> None:
        def evaluate(key: str, *_args: Any, groups: dict[str, str], **_kwargs: Any) -> FeatureFlagResult | None:
            self.flag_evaluations.append(key)
            team_key = (key, int(groups["project"]))
            return _flag(key, team_payloads[team_key] if team_key in team_payloads else self.payloads[key])

        self.enterContext(patch.object(rollout.posthoganalytics, "get_feature_flag_result", evaluate))


class TestShadowReadBackend(_ShadowTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeBackend()
        self.shadow = _RecordingBackend(self.fake)
        self.backend = self._wrapper(cast(StorageBackend, self.shadow))
        self.enterContext(use_backend(self.backend))

    @parameterized.expand(
        [
            ("shadow_raises", RuntimeError("boom"), {}, "error"),
            ("shadow_times_out", requests.Timeout(), {}, "unavailable"),
            ("shadow_differs", None, {"config": {"team": "other"}}, "mismatch"),
        ]
    )
    def test_the_caller_gets_the_primary_result(
        self, _name: str, error: Exception | None, changes: dict[str, Any], outcome: str
    ) -> None:
        row = self._row("T1", config={"team": "ours"})
        self._mirror(self.fake, row, **changes)
        self.shadow.error = error
        before = _sample("slack", outcome)

        result = self.backend.get(SLACK, team_id=self.team.id, id=row.id)
        self.worker.drain()

        assert (result.id, dict(result.config), result.access_token) == (row.id, {"team": "ours"}, "token-T1")
        assert _sample("slack", outcome) - before == 1

    @parameterized.expand(
        [
            ("not_found_is_shadowed", IntegrationNotFound("missing"), ["get"]),
            ("other_errors_are_not_shadowed", RuntimeError("primary down"), []),
        ]
    )
    def test_the_primary_error_reaches_the_caller_unchanged(
        self, _name: str, error: Exception, shadow_calls: list[str]
    ) -> None:
        with patch.object(DjangoBackend, "get", side_effect=error):
            with self.assertRaises(type(error)) as raised:
                self.backend.get(SLACK, team_id=self.team.id, id=1)
        self.worker.drain()

        assert raised.exception is error
        assert self.shadow.calls == shadow_calls

    def test_the_caller_thread_evaluates_no_flag_and_calls_no_shadow(self) -> None:
        row = self._row("T1")
        self._mirror(self.fake, row)

        self.backend.get(SLACK, team_id=self.team.id, id=row.id)

        assert (self.flag_evaluations, self.factory_calls, self.shadow.calls) == ([], 0, [])
        self.worker.drain()
        assert (rollout.SHADOW_READ_FLAG in self.flag_evaluations, self.factory_calls, self.shadow.calls) == (
            True,
            1,
            ["get"],
        )

    @parameterized.expand(
        [
            ("off_everywhere", [], ["slack"], None, ["*"], 0),
            ("dual_write_off", None, ["slack"], None, ["github"], 1),
            ("kind_not_in_the_payload", None, ["github"], None, ["*"], 0),
        ]
    )
    def test_a_gate_stops_the_shadow_read(
        self,
        _name: str,
        definitions: list[dict[str, Any]] | None,
        shadow_kinds: list[str],
        cached_kinds: list[str] | None,
        dual_write_kinds: list[str],
        dual_write_off: int,
    ) -> None:
        row = self._row("T1")
        self._mirror(self.fake, row)
        self.definitions = definitions
        if cached_kinds is not None:
            self._prime_shadow_cache(cached_kinds)
        self.payloads[rollout.SHADOW_READ_FLAG] = {"kinds": shadow_kinds}
        self.payloads[rollout.DUAL_WRITE_FLAG] = {"kinds": dual_write_kinds}
        before = _sample("slack", "dual_write_off")

        self.backend.get(SLACK, team_id=self.team.id, id=row.id)
        self.worker.drain()

        assert (self.shadow.calls, _sample("slack", "dual_write_off") - before) == ([], dual_write_off)

    def test_a_cached_flag_without_the_kind_stops_the_read_on_the_caller_thread(self) -> None:
        # A queue of one job: a slack job in the queue would push out the github job.
        self.worker = ShadowWorker(queue_size=1, autostart=False)
        self.backend = self._wrapper(cast(StorageBackend, self.shadow))
        self._prime_shadow_cache(["github"])
        slack, github = self._row("T1"), self._row("G1", kind="github")
        self._mirror(self.fake, github)
        before = _sample("github", "dropped_queue_full")

        self.backend.get(SLACK, team_id=self.team.id, id=slack.id)
        self.backend.get(RowScope(kinds=(KindScope(kind="github"),)), team_id=self.team.id, id=github.id)
        self.worker.drain()

        assert (self.shadow.calls, _sample("github", "dropped_queue_full") - before) == (["get"], 0)

    def test_a_flag_turned_off_after_the_enqueue_stops_the_job(self) -> None:
        row = self._row("T1")
        self._mirror(self.fake, row)

        self.backend.get(SLACK, team_id=self.team.id, id=row.id)
        self.payloads[rollout.SHADOW_READ_FLAG] = None
        self.worker.drain()

        assert self.shadow.calls == []

    @parameterized.expand(
        [
            ("match", "get", {}, "match"),
            ("mismatch", "get", {"errors": "TOKEN_EXPIRED"}, "mismatch"),
            ("missing_in_service", "get", None, "missing_in_service"),
            ("unreadable", "unreadable", {"sensitive_config": "raw"}, "unreadable"),
            ("list_match", "list", {}, "match"),
            ("find_missing_in_service", "find", None, "missing_in_service"),
            ("exists_match", "exists", {}, "match"),
            ("count_mismatch", "count", None, "mismatch"),
            ("get_many_match", "get_many", {}, "match"),
            (
                "withheld_secret_returned",
                "withheld",
                {"sensitive_config": {"access_token": "a", "refresh_token": "r"}},
                "mismatch",
            ),
        ]
    )
    def test_the_job_counts_the_outcome_of_the_compare(
        self, _name: str, read: str, changes: dict[str, Any] | None, outcome: str
    ) -> None:
        # A value that still looks like ciphertext after the decrypt is a secret Django cannot read.
        sensitive_config = {
            "unreadable": {"access_token": "gAAAAAnot-decryptable"},
            "withheld": {"access_token": "a", "refresh_token": "r"},
        }.get(read)
        row = self._row("T1", sensitive_config=sensitive_config)
        if changes is not None:
            self._mirror(self.fake, row, **changes)
        before = _sample("slack", outcome)

        team_filter = RowFilter(team_id=self.team.id)
        {
            "get": lambda: self.backend.get(SLACK, team_id=self.team.id, id=row.id),
            "unreadable": lambda: self.backend.get(SLACK, team_id=self.team.id, id=row.id),
            "withheld": lambda: self.backend.get(SLACK, team_id=self.team.id, id=row.id),
            "list": lambda: self.backend.list(SLACK, team_filter),
            "find": lambda: self.backend.find(SLACK, team_filter),
            "exists": lambda: self.backend.exists(SLACK, team_filter),
            "count": lambda: self.backend.count(SLACK, team_filter),
            "get_many": lambda: self.backend.get_many(SLACK, team_id=self.team.id, ids=[row.id, row.id + 1000]),
        }[read]()
        self.worker.drain()

        assert _sample("slack", outcome) - before == 1

    def test_a_row_only_in_the_service_counts_extra_in_service(self) -> None:
        row = self._row("T1")
        self._mirror(self.fake, row)
        self.fake.seed(team_id=self.team.id, kind="slack", external_id="T2")
        before = _sample("slack", "extra_in_service")

        self.backend.list(SLACK, RowFilter(team_id=self.team.id))
        self.worker.drain()

        assert _sample("slack", "extra_in_service") - before == 1

    @parameterized.expand(
        [
            ("named_kinds", SLACK_AND_GITHUB),
            ("every_kind", EVERY_KIND),
        ]
    )
    def test_a_list_compares_each_enrolled_kind_on_its_own(self, _name: str, scope: RowScope) -> None:
        self.payloads[rollout.SHADOW_READ_FLAG] = {"kinds": ["slack", "github"]}
        self.payloads[rollout.DUAL_WRITE_FLAG] = {"kinds": ["slack", "github"]}
        self._mirror(self.fake, self._row("T1"))
        self._mirror(self.fake, self._row("G1", kind="github"), config={"account": "other"})
        self._row("H1", kind="hubspot")
        keys = [
            (kind, outcome)
            for kind in ("slack", "github", "hubspot")
            for outcome in ("match", "mismatch", "missing_in_service")
        ]
        before = {key: _sample(*key) for key in keys}

        self.backend.list(scope, RowFilter(team_id=self.team.id))
        self.worker.drain()

        counted = {key: _sample(*key) - before[key] for key in keys if _sample(*key) != before[key]}
        assert counted == {("slack", "match"): 1, ("github", "mismatch"): 1}

    @parameterized.expand(
        [
            ("exists_with_every_kind_enrolled", "exists", SLACK, 1),
            ("exists_with_a_kind_not_enrolled", "exists", SLACK_AND_GITHUB, 0),
            ("count_of_every_kind", "count", EVERY_KIND, 0),
            ("not_found_with_every_kind", "get", EVERY_KIND, 0),
        ]
    )
    def test_a_value_is_shadowed_only_when_every_named_kind_is_enrolled(
        self, _name: str, read: str, scope: RowScope, shadow_calls: int
    ) -> None:
        self.payloads[rollout.SHADOW_READ_FLAG] = {"kinds": ["slack"]}
        team_filter = RowFilter(team_id=self.team.id)

        if read == "get":
            with self.assertRaises(IntegrationNotFound):
                self.backend.get(scope, team_id=self.team.id, id=0)
        else:
            getattr(self.backend, read)(scope, team_filter)
        self.worker.drain()

        assert len(self.shadow.calls) == shadow_calls

    @parameterized.expand(
        [
            ("list", lambda b, t: b.list(RowScope(kinds=None, source_rows=SourceRows.INCLUDE), RowFilter(team_id=t))),
            ("find", lambda b, t: b.find(RowScope(kinds=None, source_rows=SourceRows.INCLUDE), RowFilter(team_id=t))),
            ("list_across_teams", lambda b, t: b.list_across_teams(SLACK_WITH_SOURCE_ROWS, CrossTeamFilter())),
            ("list_of_named_teams", lambda b, t: b.list(SLACK_WITH_SOURCE_ROWS, RowFilter(team_ids=(t,)))),
            ("count_of_named_teams", lambda b, t: b.count(SLACK_WITH_SOURCE_ROWS, RowFilter(team_ids=(t,)))),
        ]
    )
    def test_a_query_that_includes_source_rows_is_not_shadowed(
        self, _name: str, read: Callable[[ShadowReadBackend, int], object]
    ) -> None:
        self._mirror(self.fake, self._row("T1"))

        read(self.backend, self.team.id)
        self.worker.drain()

        assert self.shadow.calls == []

    def test_a_lossy_number_counts_excluded_lossy_number_without_a_service_call(self) -> None:
        row = self._row("T1", config={"big": 2**53 + 1})
        self._mirror(self.fake, row)
        before = _sample("slack", "excluded_lossy_number")

        self.backend.get(SLACK, team_id=self.team.id, id=row.id)
        self.worker.drain()

        assert (_sample("slack", "excluded_lossy_number") - before, self.shadow.calls) == (1, [])

    @parameterized.expand(
        [
            ("cache_hit", ["slack"], ["slack"], ["*"], 1, 0),
            ("cache_hit_dual_write_off", ["slack"], ["slack"], ["github"], 0, 1),
            ("cache_miss_flag_on", None, ["slack"], ["*"], 1, 0),
            ("cache_miss_flag_off", None, ["github"], ["*"], 0, 0),
            ("cache_miss_dual_write_off", None, ["slack"], ["github"], 0, 1),
        ]
    )
    def test_a_large_result_counts_skipped_large_only_after_the_flag_gate(
        self,
        _name: str,
        cached_kinds: list[str] | None,
        shadow_kinds: list[str],
        dual_write_kinds: list[str],
        skipped_large: int,
        dual_write_off: int,
    ) -> None:
        for index in range(51):
            self._row(f"T{index}")
        if cached_kinds is not None:
            self._prime_shadow_cache(cached_kinds)
        self.payloads[rollout.SHADOW_READ_FLAG] = {"kinds": shadow_kinds}
        self.payloads[rollout.DUAL_WRITE_FLAG] = {"kinds": dual_write_kinds}
        before = (_sample("slack", "skipped_large"), _sample("slack", "dual_write_off"))

        self.backend.list(SLACK, RowFilter(team_id=self.team.id))
        self.worker.drain()

        counted = (_sample("slack", "skipped_large") - before[0], _sample("slack", "dual_write_off") - before[1])
        assert (counted, self.shadow.calls) == ((skipped_large, dual_write_off), [])

    def test_a_full_queue_counts_dropped_queue_full(self) -> None:
        self.worker = ShadowWorker(queue_size=1, autostart=False)
        self.backend = self._wrapper(cast(StorageBackend, self.shadow))
        first, second = self._row("T1"), self._row("T2")
        before = _sample("slack", "dropped_queue_full")

        self.backend.get(SLACK, team_id=self.team.id, id=first.id)
        self.backend.get(SLACK, team_id=self.team.id, id=second.id)
        self.worker.drain()

        assert (_sample("slack", "dropped_queue_full") - before, self.shadow.calls) == (1, ["get"])

    @parameterized.expand(
        [
            ("sampled_out", 1, 0.5, []),
            ("sampled_in_at_one_percent", 1, 0.0, ["get"]),
            ("every_read_at_one_hundred_percent", 100, 0.999, ["get"]),
        ]
    )
    def test_sample_percent(self, _name: str, sample_percent: int, rand_value: float, calls: list[str]) -> None:
        self.payloads[rollout.SHADOW_READ_FLAG] = {"kinds": ["slack"], "sample_percent": sample_percent}
        self.rand_value = rand_value
        row = self._row("T1")
        self._mirror(self.fake, row)
        before = _sample("slack", "match")

        self.backend.get(SLACK, team_id=self.team.id, id=row.id)
        self.worker.drain()

        assert (self.shadow.calls, _sample("slack", "match") - before) == (calls, len(calls))

    @parameterized.expand(
        [
            # With the random at 0.999, the jitter makes the get interval 600 * 1.1996 seconds.
            ("get_inside_its_interval", "get", 719, 0),
            ("get_after_its_interval", "get", 720, 1),
            ("list_inside_its_interval", "list", 30 * 60 - 1, 0),
            ("list_after_its_interval", "list", 30 * 60, 1),
        ]
    )
    def test_the_row_limiter_admits_a_repeat_read_after_its_interval(
        self, _name: str, read: str, elapsed: float, repeats: int
    ) -> None:
        row = self._row("T1")
        self._mirror(self.fake, row)
        self.rand_value = 0.999

        def do_read() -> None:
            if read == "get":
                self.backend.get(SLACK, team_id=self.team.id, id=row.id)
            else:
                self.backend.list(SLACK, RowFilter(team_id=self.team.id))

        do_read()
        self.clock.now += elapsed
        do_read()
        self.worker.drain()

        assert len(self.shadow.calls) == 1 + repeats

    def test_both_spellings_of_an_id_share_one_limiter_entry(self) -> None:
        row = self._row("T1")
        self._mirror(self.fake, row)

        self.backend.get(SLACK, team_id=self.team.id, id=cast(int, str(row.id)))
        self.backend.get(SLACK, team_id=self.team.id, id=row.id)
        self.worker.drain()

        assert self.shadow.calls == ["get"]

    @parameterized.expand(
        [
            ("create", lambda b, t, r: b.create(NewIntegration(team_id=t, kind="slack", external_id="N", config={}))),
            ("update", lambda b, t, r: b.update(SLACK, team_id=t, id=r, patch=IntegrationPatch(errors="x"))),
            ("delete", lambda b, t, r: b.delete(SLACK, team_id=t, id=r)),
            ("find_across_teams", lambda b, t, r: b.find(SLACK, RowFilter(team_ids=(t,)))),
            ("count_by_external_ids", lambda b, t, r: b.count_by_external_ids(SLACK, external_ids=["T1"])),
            ("exists_of_every_team", lambda b, t, r: b.exists(SLACK, RowFilter())),
            ("count_of_named_teams_and_every_kind", lambda b, t, r: b.count(EVERY_KIND, RowFilter(team_ids=(t,)))),
            ("list_of_every_kind_across_teams", lambda b, t, r: b.list(EVERY_KIND, RowFilter(team_ids=(t,)))),
            ("list_across_teams_after_id", lambda b, t, r: b.list_across_teams(SLACK, CrossTeamFilter(after_id=0))),
            ("list_across_teams_with_limit", lambda b, t, r: b.list_across_teams(SLACK, CrossTeamFilter(limit=10))),
            ("get_by_external_id_not_found_in_django", _get_missing_by_external_id),
        ]
    )
    def test_writes_and_unshadowed_reads_never_reach_the_shadow(
        self, _name: str, operation: Callable[[ShadowReadBackend, int, int], object]
    ) -> None:
        row = self._row("T1")
        self._mirror(self.fake, row)
        before = _total("slack")

        operation(self.backend, self.team.id, row.id)
        self.worker.drain()

        assert (self.shadow.calls, self.factory_calls, _total("slack") - before) == ([], 0, 0)

    def test_a_warehouse_source_row_counts_with_its_real_kind(self) -> None:
        row = Integration._base_manager.create(
            team=self.team,
            kind="stripe",
            integration_id="acct_1",
            config={"auth_type": "token", "warehouse_source_type": "Stripe"},
            sensitive_config={"api_key": "secret"},
        )
        row = Integration._base_manager.get(id=row.id)
        self._mirror(self.fake, row)
        before = _sample("stripe", "match")

        found = IntegrationManager.source("stripe").token.get(self.team.id, row.id)
        self.worker.drain()

        assert found.id == row.id
        assert (self.shadow.calls, _sample("stripe", "match") - before) == (["get"], 1)


class TestCrossTeamShadowReads(_ShadowTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeBackend()
        self.shadow = _RecordingBackend(self.fake)
        self.backend = self._wrapper(cast(StorageBackend, self.shadow))
        self.other_team = Team.objects.create(organization=self.organization, name="other")
        self.team_payloads: dict[tuple[str, int], Any] = {}
        self._patch_team_payloads(self.team_payloads)

    @parameterized.expand(
        [
            ("get_by_external_id_match", "get_by_external_id", {}, "match"),
            ("get_by_external_id_config_mismatch", "get_by_external_id", {"config": {"team": "other"}}, "mismatch"),
            ("get_by_external_id_missing_in_service", "get_by_external_id", None, "missing_in_service"),
            ("list_across_teams_match", "list_across_teams", {}, "match"),
            ("list_across_teams_errors_mismatch", "list_across_teams", {"errors": "TOKEN_EXPIRED"}, "mismatch"),
            ("list_of_named_teams_match", "list_of_named_teams", {}, "match"),
            ("list_of_every_team_match", "list_of_every_team", {}, "match"),
            ("list_of_every_team_missing_in_service", "list_of_every_team", None, "missing_in_service"),
            ("exists_of_named_teams_match", "exists_of_named_teams", {}, "match"),
            ("count_of_named_teams_mismatch", "count_of_named_teams", None, "mismatch"),
        ]
    )
    def test_the_job_counts_the_outcome_of_a_read_across_teams(
        self, _name: str, read: str, changes: dict[str, Any] | None, outcome: str
    ) -> None:
        row = self._row("T1", config={"team": "ours"})
        if changes is not None:
            self._mirror(self.fake, row, **changes)
        teams = RowFilter(team_ids=(self.team.id, self.other_team.id))
        before = _sample("slack", outcome)

        result = {
            "get_by_external_id": lambda: self.backend.get_by_external_id(SLACK, external_id="T1", id=row.id),
            "list_across_teams": lambda: self.backend.list_across_teams(SLACK, CrossTeamFilter()),
            "list_of_named_teams": lambda: self.backend.list(SLACK, teams),
            "list_of_every_team": lambda: self.backend.list(SLACK, RowFilter(external_id="T1")),
            "exists_of_named_teams": lambda: self.backend.exists(SLACK, teams),
            "count_of_named_teams": lambda: self.backend.count(SLACK, teams),
        }[read]()
        self.worker.drain()

        assert _sample("slack", outcome) - before == 1
        assert result in (True, 1, [row], row)

    @parameterized.expand(
        [
            ("at_the_cap", 200, None, ["slack"], "match", 1, ["list_across_teams"]),
            ("over_the_cap_with_a_cached_flag", 201, ["slack"], ["slack"], "skipped_large", 1, []),
            ("over_the_cap_on_a_cache_miss", 201, None, ["slack"], "skipped_large", 1, []),
            ("over_the_cap_on_a_cache_miss_with_the_flag_off", 201, None, ["github"], "skipped_large", 0, []),
        ]
    )
    def test_a_result_over_200_rows_counts_skipped_large_only_after_the_flag_gate(
        self,
        _name: str,
        rows: int,
        cached_kinds: list[str] | None,
        shadow_kinds: list[str],
        outcome: str,
        counted: int,
        calls: list[str],
    ) -> None:
        Integration._base_manager.bulk_create(
            [
                Integration(team=team, kind="slack", integration_id=f"T{index}", config={}, sensitive_config={})
                for index in range(rows)
                for team in [self.team if index % 2 else self.other_team]
            ]
        )
        for row in Integration._base_manager.filter(kind="slack"):
            self._mirror(self.fake, row)
        if cached_kinds is not None:
            self._prime_shadow_cache(cached_kinds)
            rollout.shadow_read_settings(self.other_team.id)
        self.payloads[rollout.SHADOW_READ_FLAG] = {"kinds": shadow_kinds}
        before = (_sample("slack", outcome), _total("slack"))

        self.backend.list_across_teams(SLACK, CrossTeamFilter())
        self.worker.drain()

        delta = (_sample("slack", outcome) - before[0], _total("slack") - before[1])
        assert (delta, self.shadow.calls) == ((counted, counted), calls)

    def test_only_rows_of_teams_enrolled_on_both_flags_are_compared(self) -> None:
        third_team = Team.objects.create(organization=self.organization, name="third")
        self.payloads[rollout.SHADOW_READ_FLAG] = {"kinds": ["slack"]}
        self.team_payloads[(rollout.SHADOW_READ_FLAG, self.other_team.id)] = None
        self.team_payloads[(rollout.DUAL_WRITE_FLAG, third_team.id)] = {"kinds": ["github"]}
        self._mirror(self.fake, self._row("T1"))
        # Only in Django, of teams that are not enrolled, so neither counts as missing in the service.
        self._row("O1", team=self.other_team)
        self._row("H1", team=third_team)
        # Only in the service, of a team that is not enrolled, so it does not count as extra in the service.
        service_only = self._row("O2", team=self.other_team)
        self._mirror(self.fake, service_only)
        Integration._base_manager.filter(id=service_only.id).delete()
        outcomes = ("match", "mismatch", "missing_in_service", "extra_in_service", "dual_write_off")
        before = {outcome: _sample("slack", outcome) for outcome in outcomes}

        self.backend.list_across_teams(SLACK, CrossTeamFilter())
        self.worker.drain()

        counted = {outcome: _sample("slack", outcome) - before[outcome] for outcome in outcomes}
        assert counted == {
            "match": 1,
            "mismatch": 0,
            "missing_in_service": 0,
            "extra_in_service": 0,
            "dual_write_off": 1,
        }

    def test_a_row_of_another_named_kind_only_in_the_service_counts_extra_in_service(self) -> None:
        self._mirror(self.fake, self._row("T1"))
        service_only = self._row("G1", kind="github")
        self._mirror(self.fake, service_only)
        Integration._base_manager.filter(id=service_only.id).delete()
        before = (_sample("slack", "match"), _sample("github", "extra_in_service"))

        self.backend.list_across_teams(SLACK_AND_GITHUB, CrossTeamFilter())
        self.worker.drain()

        assert (_sample("slack", "match") - before[0], _sample("github", "extra_in_service") - before[1]) == (1, 1)

    @parameterized.expand(
        [
            ("count_above_the_row_limit", "count", (0,), 2, "MAX_CROSS_TEAM_ROWS"),
            ("exists_with_more_pairs_than_the_limit", "exists", (0, 1), 1, "MAX_CROSS_TEAM_ROWS"),
            ("list_with_more_rows_than_the_limit", "list", (0,), 2, "MAX_CROSS_TEAM_ROWS"),
            ("exists_naming_more_teams_than_the_team_limit", "exists", (0, 1), 1, "MAX_CROSS_TEAM_TEAMS"),
        ]
    )
    def test_a_read_over_the_limit_counts_skipped_large_without_a_service_call(
        self, _name: str, read: str, team_indexes: tuple[int, ...], rows: int, limit: str
    ) -> None:
        self.enterContext(patch.object(shadow_backend, limit, 1))
        teams = [self.team, self.other_team]
        for index in range(rows):
            self._row(f"T{index}")
        before = _sample("slack", "skipped_large")

        getattr(self.backend, read)(SLACK, RowFilter(team_ids=tuple(teams[index].id for index in team_indexes)))
        self.worker.drain()

        assert (_sample("slack", "skipped_large") - before, self.shadow.calls) == (1, [])

    @parameterized.expand([("list_across_teams",), ("list_of_named_teams",)])
    def test_the_replay_names_only_the_enrolled_teams_of_each_kind(self, read: str) -> None:
        self.team_payloads[(rollout.SHADOW_READ_FLAG, self.other_team.id)] = {"kinds": ["slack"]}
        for row in (self._row("T1"), self._row("G1", kind="github"), self._row("O1", team=self.other_team)):
            self._mirror(self.fake, row)
        teams = (self.team.id, self.other_team.id)

        if read == "list_across_teams":
            self.backend.list_across_teams(SLACK_AND_GITHUB, CrossTeamFilter())
        else:
            self.backend.list(SLACK_AND_GITHUB, RowFilter(team_ids=teams))
        self.worker.drain()

        requested = {
            (frozenset(kind.kind for kind in scope.kinds), row_filter.team_ids)
            for scope, row_filter in self.shadow.arguments
        }
        assert requested == {(frozenset({"slack"}), teams), (frozenset({"github"}), (self.team.id,))}

    def test_a_list_of_more_teams_than_the_limit_evaluates_the_flags_of_the_first_teams_only(self) -> None:
        self.enterContext(patch.object(shadow_backend, "MAX_CROSS_TEAM_TEAMS", 1))
        for row in (self._row("T1"), self._row("O1", team=self.other_team)):
            self._mirror(self.fake, row)
        before = _sample("slack", "skipped_large")

        self.backend.list_across_teams(SLACK, CrossTeamFilter())
        self.worker.drain()

        assert (_sample("slack", "skipped_large") - before, self.shadow.calls) == (1, [])
        assert sorted(self.flag_evaluations) == [rollout.DUAL_WRITE_FLAG, rollout.SHADOW_READ_FLAG]

    @parameterized.expand([("count",), ("list_across_teams",)])
    def test_equal_team_filters_share_one_limiter_interval(self, read: str) -> None:
        def do_read(team_ids: tuple[int, ...]) -> None:
            if read == "count":
                self.backend.count(SLACK, RowFilter(team_ids=team_ids))
            else:
                self.backend.list_across_teams(SLACK, CrossTeamFilter(team_ids=team_ids))

        self._mirror(self.fake, self._row("T1"))
        do_read((self.team.id, self.other_team.id))
        do_read((self.other_team.id, self.team.id, self.team.id))
        self.worker.drain()

        assert len(self.shadow.calls) == 1

    def test_a_service_row_outside_the_requested_teams_counts_mismatch(self) -> None:
        self._mirror(self.fake, self._row("T1"))
        # The fake ignores the team selector of a read by external id, like a service that reads out of scope.
        service_only = self._row("T1", team=self.other_team)
        self._mirror(self.fake, service_only)
        Integration._base_manager.filter(id=service_only.id).delete()
        before = (_sample("slack", "match"), _sample("slack", "mismatch"))

        self.backend.list(SLACK, RowFilter(external_id="T1"))
        self.worker.drain()

        assert (_sample("slack", "match") - before[0], _sample("slack", "mismatch") - before[1]) == (0, 1)

    def test_the_groups_of_one_job_share_the_service_row_limit(self) -> None:
        self.enterContext(patch.object(shadow_backend, "MAX_CROSS_TEAM_ROWS", 4))
        self.team_payloads[(rollout.SHADOW_READ_FLAG, self.other_team.id)] = {"kinds": ["slack"]}
        for row in (self._row("T1"), self._row("O1", team=self.other_team)):
            self._mirror(self.fake, row)
        # Three more service rows: the slack group answers 4 rows and the github group 1, 5 in all.
        for external_id, kind in (("S1", "slack"), ("S2", "slack"), ("G1", "github")):
            service_only = self._row(external_id, kind=kind)
            self._mirror(self.fake, service_only)
            Integration._base_manager.filter(id=service_only.id).delete()
        before = _sample("slack", "skipped_large")

        self.backend.list(SLACK_AND_GITHUB, RowFilter(team_ids=(self.team.id, self.other_team.id)))
        self.worker.drain()

        assert _sample("slack", "skipped_large") - before == 1

    def test_a_read_refused_by_the_token_bucket_keeps_no_limiter_interval(self) -> None:
        def count(index: int) -> None:
            self.backend.count(SLACK, RowFilter(team_ids=(self.team.id,), where={"index": index}))

        for index in range(4):
            count(index)
        self.clock.now += 10
        count(3)
        self.worker.drain()

        assert self.shadow.calls == ["count"] * 4

    def test_a_bucket_refused_read_does_not_evict_an_active_limiter_entry(self) -> None:
        self.backend._cross_team_limiter = RowLimiter(
            interval_seconds=60 * 60, max_entries=3, clock=self.clock, rand=lambda: self.rand_value
        )

        def count(index: int) -> None:
            self.backend.count(SLACK, RowFilter(team_ids=(self.team.id,), where={"index": index}))

        for index in range(4):
            count(index)
        self.clock.now += 10
        count(0)
        count(3)
        self.worker.drain()

        assert [row_filter.where["index"] for _scope, row_filter in self.shadow.arguments] == [0, 1, 2, 3]

    def test_the_job_loads_the_teams_of_both_flags_with_one_query_each(self) -> None:
        third_team = Team.objects.create(organization=self.organization, name="third")
        for index, team in enumerate([self.team, self.other_team, third_team]):
            self._mirror(self.fake, self._row(f"T{index}", team=team))
        self.backend.list_across_teams(SLACK, CrossTeamFilter())

        with self.assertNumQueries(2):
            self.worker.drain()

        assert self.shadow.calls == ["list_across_teams"]

    @parameterized.expand(
        [
            ("value_with_a_team_off", "count", {"kinds": []}, 0),
            ("value_with_every_team_on", "count", {"kinds": ["slack"]}, 1),
            ("list_with_a_team_off", "list", {"kinds": []}, 1),
        ]
    )
    def test_a_value_needs_every_named_team_enrolled_and_a_list_does_not(
        self, _name: str, read: str, other_team_payload: dict[str, Any], calls: int
    ) -> None:
        self._mirror(self.fake, self._row("T1"))
        self.team_payloads[(rollout.SHADOW_READ_FLAG, self.other_team.id)] = other_team_payload

        getattr(self.backend, read)(SLACK, RowFilter(team_ids=(self.team.id, self.other_team.id)))
        self.worker.drain()

        assert len(self.shadow.calls) == calls

    @parameterized.expand(
        [
            ("get_by_external_id_inside_its_interval", "get_by_external_id", 60 * 60 - 1, 0),
            ("get_by_external_id_after_its_interval", "get_by_external_id", 60 * 60, 1),
            ("list_across_teams_inside_its_interval", "list_across_teams", 60 * 60 - 1, 0),
            ("list_across_teams_after_its_interval", "list_across_teams", 60 * 60, 1),
            ("count_inside_its_interval", "count", 60 * 60 - 1, 0),
            ("count_after_its_interval", "count", 60 * 60, 1),
        ]
    )
    def test_the_cross_team_limiter_admits_a_repeat_read_after_60_minutes(
        self, _name: str, read: str, elapsed: float, repeats: int
    ) -> None:
        row = self._row("T1")
        self._mirror(self.fake, row)

        def do_read() -> None:
            if read == "get_by_external_id":
                self.backend.get_by_external_id(SLACK, external_id="T1", id=row.id)
            elif read == "list_across_teams":
                self.backend.list_across_teams(SLACK, CrossTeamFilter())
            else:
                self.backend.count(SLACK, RowFilter(team_ids=(self.team.id,)))

        do_read()
        self.clock.now += elapsed
        do_read()
        self.worker.drain()

        assert len(self.shadow.calls) == 1 + repeats


class TestShadowReadAcceptance(_ShadowTestBase):
    @parameterized.expand([("off_everywhere",), ("cached_off_for_the_team",)])
    def test_a_read_with_the_flag_off_adds_no_query_and_no_request(self, name: str) -> None:
        row = self._row("T1")
        if name == "off_everywhere":
            self.definitions = []
        else:
            self._prime_shadow_cache([])
        session = _FailingSession()
        wrapper = self._wrapper(ServiceBackend(session=cast(Any, session)))

        with CaptureQueriesContext(connection) as plain:
            DjangoBackend().get(SLACK, team_id=self.team.id, id=row.id)
        with CaptureQueriesContext(connection) as wrapped:
            wrapper.get(SLACK, team_id=self.team.id, id=row.id)
        self.worker.drain()

        assert len(wrapped.captured_queries) == len(plain.captured_queries)
        assert (self.factory_calls, self.flag_evaluations, session.calls) == (0, [], 0)


class TestShadowReadOverTheServiceStub(_ShadowTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeBackend()
        key_path, public_key = write_signing_key(self.enterContext(tempfile.TemporaryDirectory()))
        self.stub = CredentialsServiceStub(self.fake, public_key)
        self.enterContext(
            override_settings(CREDENTIALS_SERVICE_URL=URL, CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH=key_path)
        )
        self.session: Any = self.stub

    def _backend(self) -> ShadowReadBackend:
        return self._wrapper(shadow_service_backend(session=self.session))

    def _resolved_refs(self) -> list[list[str]]:
        return [claims["refs"] for _method, path, claims, _headers in self.stub.calls if path == "/resolve"]

    def test_the_shadow_resolves_only_the_enrolled_kinds(self) -> None:
        self.payloads[rollout.SHADOW_READ_FLAG] = {"kinds": ["slack"]}
        slack = self._row("T1")
        self._mirror(self.fake, slack)
        self._mirror(self.fake, self._row("G1", kind="github"))
        before = _sample("slack", "match")

        self._backend().list(EVERY_KIND, RowFilter(team_id=self.team.id))
        self.worker.drain()

        assert _sample("slack", "match") - before == 1
        assert {tuple(claims.get("kinds", ())) for _m, _p, claims, _h in self.stub.calls} == {("slack",)}
        assert self._resolved_refs() == [[str(slack.id)]]

    def test_get_many_resolves_only_the_rows_the_primary_returned(self) -> None:
        row = self._row("T1")
        self._mirror(self.fake, row)
        before = _sample("slack", "match")

        self._backend().get_many(SLACK, team_id=self.team.id, ids=[row.id, *range(10**6, 10**6 + 500)])
        self.worker.drain()

        assert (_sample("slack", "match") - before, self._resolved_refs()) == (1, [[str(row.id)]])

    def test_a_get_of_a_row_of_another_kind_counts_forbidden_without_decrypting_it(self) -> None:
        github = self._row("G1", kind="github")
        self._mirror(self.fake, github)
        before = _sample("slack", "forbidden")

        with self.assertRaises(IntegrationNotFound):
            self._backend().get(SLACK, team_id=self.team.id, id=github.id)
        self.worker.drain()

        resolve_kinds = [claims.get("kinds") for _m, path, claims, _h in self.stub.calls if path == "/resolve"]
        assert (_sample("slack", "forbidden") - before, resolve_kinds) == (1, [["slack"]])

    def test_a_service_list_above_the_row_limit_resolves_nothing(self) -> None:
        self._mirror(self.fake, self._row("T1"))
        for index in range(MAX_TEAM_ROWS):
            self.fake.seed(team_id=self.team.id, kind="slack", external_id=f"S{index}")
        before = _sample("slack", "skipped_large")

        self._backend().list(SLACK, RowFilter(team_id=self.team.id))
        self.worker.drain()

        assert (_sample("slack", "skipped_large") - before, self._resolved_refs()) == (1, [])

    def test_a_listed_row_of_another_team_is_not_resolved(self) -> None:
        self._row("T1")
        page = {
            "results": [
                {
                    "team_id": self.team.id + 1,
                    "reference": "5",
                    "legacy_id": 5,
                    "created_at": "2026-01-01T00:00:00+00:00",
                }
            ],
            "next": None,
        }
        session = _CannedSession(response(200, page))
        self.session = session
        before = _sample("slack", "error")

        self._backend().list(SLACK, RowFilter(team_id=self.team.id))
        self.worker.drain()

        assert (_sample("slack", "error") - before, len(session.timeouts)) == (1, 1)

    @parameterized.expand(
        [
            ("same_version", "get", 0, "match"),
            ("service_behind", "get", -1, "service_behind"),
            ("service_ahead", "get", 1, "service_ahead"),
            ("no_source_version", "get", None, "match"),
            ("list_across_teams_service_behind", "list_across_teams", -1, "service_behind"),
            ("list_across_teams_service_ahead", "list_across_teams", 1, "service_ahead"),
            ("get_by_external_id_service_behind", "get_by_external_id", -1, "service_behind"),
        ]
    )
    def test_the_source_version_decides_the_version_outcome(
        self, _name: str, read: str, version_offset: int | None, outcome: str
    ) -> None:
        row = self._row(
            "T1", config={"refreshed_at": 1}, sensitive_config={"access_token": "a", "refresh_token": "hidden"}
        )
        self._mirror(self.fake, row)
        if version_offset is not None:
            self.stub.source_versions[row.id] = row.row_version + version_offset
        before = _sample("slack", outcome)

        backend = self._backend()
        {
            "get": lambda: backend.get(SLACK, team_id=self.team.id, id=row.id),
            "list_across_teams": lambda: backend.list_across_teams(SLACK, CrossTeamFilter()),
            "get_by_external_id": lambda: backend.get_by_external_id(SLACK, external_id="T1", id=row.id),
        }[read]()
        self.worker.drain()

        assert _sample("slack", outcome) - before == 1
        assert {claims["caller"] for _method, _path, claims, _headers in self.stub.calls} == {"integrations-shadow"}

    @parameterized.expand(
        [
            ("forbidden_kind", response(403, {"error": {"code": "forbidden_kind", "message": "m"}}), "forbidden"),
            ("forbidden_op", response(403, {"error": {"code": "forbidden_op", "message": "m"}}), "forbidden"),
            ("server_error", response(500, {"error": {"code": "internal", "message": "m"}}), "unavailable"),
            ("rate_limited", response(429, {"error": {"code": "rate_limited", "message": "m"}}), "unavailable"),
            ("timeout", requests.Timeout(), "unavailable"),
            ("connection_error", requests.ConnectionError(), "unavailable"),
            ("bad_request", response(400, {"error": {"code": "validation", "message": "m"}}), "error"),
            ("rejected_token", response(401), "error"),
        ]
    )
    def test_a_service_failure_maps_to_an_outcome_after_one_attempt(
        self, _name: str, answer: requests.Response | Exception, outcome: str
    ) -> None:
        row = self._row("T1")
        session = _CannedSession(answer)
        self.session = session
        before = _sample("slack", outcome)

        self._backend().get(SLACK, team_id=self.team.id, id=row.id)
        self.worker.drain()

        assert (_sample("slack", outcome) - before, session.timeouts) == (1, [2])

    @parameterized.expand(
        [
            ("get_by_external_id", "read_by_external_id"),
            ("list_across_teams", "list_across_teams"),
            ("list_with_a_config_filter", "list_across_teams"),
        ]
    )
    def test_a_deployment_without_the_cross_team_op_counts_forbidden(self, read: str, refused_op: str) -> None:
        row = self._row("T1", config={"team": "ours"})
        self._mirror(self.fake, row)
        self.stub.refused_ops = {refused_op}
        backend = self._backend()
        before = _sample("slack", "forbidden")

        with capture_logs() as logs:
            result = {
                "get_by_external_id": lambda: backend.get_by_external_id(SLACK, external_id="T1", id=row.id),
                "list_across_teams": lambda: backend.list_across_teams(SLACK, CrossTeamFilter()),
                "list_with_a_config_filter": lambda: backend.list(SLACK, RowFilter(where={"team": "ours"})),
            }[read]()
            self.worker.drain()

        assert result in (row, [row])
        assert _sample("slack", "forbidden") - before == 1
        failed = [log for log in logs if log["event"] == "integrations_shadow_read_failed"]
        assert [(log["operation"], log["service_op"], log["kinds"]) for log in failed] == [
            (read.removesuffix("_with_a_config_filter"), refused_op, ["slack"])
        ]

    @parameterized.expand([("get_by_external_id",), ("list_of_every_team",)])
    def test_a_read_by_external_id_asks_the_service_for_the_teams_of_the_sample_only(self, read: str) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        row = self._row("T1")
        self._mirror(self.fake, row)
        service_only = self._row("T1", team=other_team)
        self._mirror(self.fake, service_only)
        Integration._base_manager.filter(id=service_only.id).delete()
        backend = self._backend()
        before = _sample("slack", "match")

        if read == "get_by_external_id":
            backend.get_by_external_id(SLACK, external_id="T1", id=row.id)
        else:
            backend.list(SLACK, RowFilter(external_id="T1"))
        self.worker.drain()

        requested = [
            query.get("team_id") for _method, path, query, _body in self.stub.requests if "by-external-id" in path
        ]
        assert (requested, _sample("slack", "match") - before) == ([[str(self.team.id)]], 1)

    def test_the_service_row_limit_counts_rows_that_the_auth_type_filter_drops(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        row = self._row("T1")
        self._mirror(self.fake, row)
        self._mirror(self.fake, self._row("T1", team=other_team, config={"auth_type": "token"}))
        oauth_only = RowScope(kinds=(KindScope(kind="slack", auth_types=frozenset({AuthType.OAUTH})),))
        limited = shadow_service_backend(session=self.session).without_secrets(max_rows=1)

        with self.assertRaises(ServiceRowLimitExceeded):
            limited.get_by_external_id(oauth_only, external_id="T1", id=row.id)

    def test_a_service_read_past_the_row_limit_counts_skipped_large(self) -> None:
        self.enterContext(patch.object(shadow_backend, "MAX_CROSS_TEAM_ROWS", 2))
        self._mirror(self.fake, self._row("T1"))
        for external_id in ("S1", "S2"):
            service_only = self._row(external_id)
            self._mirror(self.fake, service_only)
            Integration._base_manager.filter(id=service_only.id).delete()
        backend = self._backend()
        before = (_sample("slack", "skipped_large"), _total("slack"))

        backend.list_across_teams(SLACK, CrossTeamFilter())
        self.worker.drain()

        assert (_sample("slack", "skipped_large") - before[0], _total("slack") - before[1]) == (1, 1)
        assert [claims["ops"] for _method, _path, claims, _headers in self.stub.calls] == [["list_across_teams"]]

    def test_the_shared_row_budget_caps_the_next_page_limit_across_teams(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        self.enterContext(patch.object(shadow_backend, "MAX_CROSS_TEAM_ROWS", 3))
        self._mirror(self.fake, self._row("T0"))
        for external_id in ("S1", "S2"):
            service_only = self._row(external_id)
            self._mirror(self.fake, service_only)
            Integration._base_manager.filter(id=service_only.id).delete()
        for index in range(5):
            service_only = self._row(f"O{index}", team=other_team)
            self._mirror(self.fake, service_only)
            Integration._base_manager.filter(id=service_only.id).delete()
        before = _sample("slack", "skipped_large")

        self._backend().count(SLACK, RowFilter(team_ids=(self.team.id, other_team.id)))
        self.worker.drain()

        limits = [query["limit"] for _method, _path, query, _body in self.stub.requests]
        assert (_sample("slack", "skipped_large") - before, limits) == (1, [["4"], ["1"]])

    def test_the_shared_row_budget_counts_filtered_external_id_rows_across_groups(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        self.enterContext(patch.object(shadow_backend, "MAX_CROSS_TEAM_ROWS", 4))
        self._patch_team_payloads(
            {
                (rollout.SHADOW_READ_FLAG, self.team.id): {"kinds": ["slack"]},
                (rollout.SHADOW_READ_FLAG, other_team.id): {"kinds": ["github"]},
            }
        )
        self._row("T1")
        self._mirror(self.fake, self._row("T1", kind="github", team=other_team))
        for _ in range(4):
            self.fake.seed(team_id=self.team.id, kind="slack", external_id="T1", config={"auth_type": "token"})
        oauth_both = RowScope(
            kinds=(
                KindScope(kind="slack", auth_types=frozenset({AuthType.OAUTH})),
                KindScope(kind="github", auth_types=frozenset({AuthType.OAUTH})),
            )
        )
        before = _sample("slack", "skipped_large")

        self._backend().list(oauth_both, RowFilter(external_id="T1"))
        self.worker.drain()

        limits = [query["limit"] for _method, _path, query, _body in self.stub.requests]
        assert (_sample("slack", "skipped_large") - before, limits) == (1, [["5"], ["1"]])

    @parameterized.expand([("exhausted", 1, "skipped_budget"), ("exact_limit", 2, "missing_in_service")])
    def test_empty_responses_share_the_attempt_budget_across_groups(
        self, _name: str, attempts: int, outcome: str
    ) -> None:
        self.enterContext(patch.object(shadow_backend, "MAX_CROSS_TEAM_ATTEMPTS", attempts))
        other_team = Team.objects.create(organization=self.organization, name="other")
        self._patch_team_payloads(
            {
                (rollout.SHADOW_READ_FLAG, self.team.id): {"kinds": ["slack"]},
                (rollout.SHADOW_READ_FLAG, other_team.id): {"kinds": ["github"]},
            }
        )
        expected_ids = {self._row("T1").id, self._row("G1", kind="github", team=other_team).id}
        before = {kind: (_sample(kind, outcome), _total(kind)) for kind in ("slack", "github")}

        rows = self._backend().list_across_teams(SLACK_AND_GITHUB, CrossTeamFilter())
        self.worker.drain()

        assert {row.id for row in rows} == expected_ids
        assert len(self.stub.requests) == attempts
        for kind, (previous_outcome, previous_total) in before.items():
            assert (_sample(kind, outcome) - previous_outcome, _total(kind) - previous_total) == (1, 1)

    @parameterized.expand(
        [
            ("empty_page_with_cursor", True, 1, (0.0,), "replay_attempts_exhausted"),
            ("deadline_before_next_page", False, 2, (2.0,), "replay_deadline_exceeded"),
            ("late_last_page", False, 2, (1.5, 0.5), "replay_deadline_exceeded"),
            ("within_budget", False, 2, (1.5, 0.25), None),
        ]
    )
    def test_pages_share_the_attempt_and_time_budget(
        self,
        _name: str,
        empty_page_with_cursor: bool,
        attempts: int,
        elapsed_per_page: tuple[float, ...],
        error_code: str | None,
    ) -> None:
        self.enterContext(patch.object(shadow_backend, "MAX_CROSS_TEAM_ATTEMPTS", attempts))
        self.enterContext(patch.object(shadow_backend, "SHADOW_TIMEOUT_SECONDS", 2.0))
        self.enterContext(patch.object(service_backend_module, "PAGE_SIZE", 1))
        if not empty_page_with_cursor:
            self._mirror(self.fake, self._row("T1"))
            self._mirror(self.fake, self._row("T2"))
        request = self.stub.request
        requests_sent: list[tuple[float, bool, bool]] = []

        def page(
            method: str, url: str, *, timeout: float, params: dict[str, Any], allow_redirects: bool, **kwargs: Any
        ) -> requests.Response:
            page_index = len(requests_sent)
            requests_sent.append((timeout, "after" in params, allow_redirects))
            self.clock.now += elapsed_per_page[page_index]
            if empty_page_with_cursor:
                return response(200, {"results": [], "next": "next-page"})
            return request(method, url, params=params, **kwargs)

        self.enterContext(patch.object(self.stub, "request", side_effect=page))
        outcome = "match" if error_code is None else "skipped_budget"
        before = (_sample("slack", outcome), _total("slack"))

        with capture_logs() as logs:
            assert self._backend().count(SLACK, RowFilter(team_ids=(self.team.id,))) == (
                0 if empty_page_with_cursor else 2
            )
            self.worker.drain()

        assert requests_sent == (
            [(2.0, False, False)] if len(elapsed_per_page) == 1 else [(2.0, False, False), (0.5, True, False)]
        )
        assert (_sample("slack", outcome) - before[0], _total("slack") - before[1]) == (1, 1)
        assert [log["error_code"] for log in logs if log["event"] == "integrations_shadow_read_failed"] == (
            [] if error_code is None else [error_code]
        )

    @parameterized.expand(
        [
            ("exists_wrong_team", "exists", "wrong_team"),
            ("count_wrong_team", "count", "wrong_team"),
            ("count_wrong_kind", "count", "wrong_kind"),
            ("get_by_external_id_wrong_team", "get_by_external_id", "wrong_team"),
        ]
    )
    def test_an_out_of_scope_service_row_on_a_scalar_or_single_row_replay_counts_mismatch(
        self, _name: str, read: str, defect: str
    ) -> None:
        row = self._row("T1")
        bad_row = {
            "id": "00000000-0000-0000-0000-000000000099",
            "legacy_id": row.id if read == "get_by_external_id" else 999999,
            "reference": str(row.id if read == "get_by_external_id" else 999999),
            "team_id": self.team.id + 1 if defect == "wrong_team" else self.team.id,
            "kind": "github" if defect == "wrong_kind" else "slack",
            "integration_id": "T1",
            "config": {},
            "errors": "",
            "created_at": "2026-01-01T00:00:00+00:00",
            "created_by_id": None,
            "auth_type": "oauth",
            "is_source_row": False,
            "version": 1,
        }
        self.session = _CannedSession(response(200, {"results": [bad_row], "next": None}))
        before = (_sample("slack", "match"), _sample("slack", "mismatch"))

        with capture_logs() as logs:
            if read == "get_by_external_id":
                self._backend().get_by_external_id(SLACK, external_id="T1", id=row.id)
            else:
                getattr(self._backend(), read)(SLACK, RowFilter(team_ids=(self.team.id,)))
            self.worker.drain()

        assert (_sample("slack", "match") - before[0], _sample("slack", "mismatch") - before[1]) == (0, 1)
        differs = [log for log in logs if log["event"] == "integrations_shadow_read_differs"]
        assert [(log["reason"], "legacy_ids" in log) for log in differs] == [("outside_requested_scope", False)]

    def test_a_row_from_another_enrolled_group_in_the_wrong_group_response_counts_mismatch(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        self._patch_team_payloads(
            {
                (rollout.SHADOW_READ_FLAG, self.team.id): {"kinds": ["slack"]},
                (rollout.SHADOW_READ_FLAG, other_team.id): {"kinds": ["github"]},
            }
        )
        slack_row = self._row("T1")
        github_row = self._row("G1", kind="github", team=other_team)
        self._mirror(self.fake, slack_row)
        self._mirror(self.fake, github_row)
        stub, fake = self.stub, self.fake

        class _SwappedGroupSession:
            def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
                answer = stub.request(method, url, **kwargs)
                if "/list-across-teams" in url:
                    rows = answer.json()["results"]
                    swapped = (
                        fake._rows[github_row.id] if rows and rows[0]["kind"] == "slack" else fake._rows[slack_row.id]
                    )
                    return response(200, {"results": [stub._json(swapped)], "next": None})
                return answer

        self.session = _SwappedGroupSession()
        before = (
            _sample("slack", "match"),
            _sample("slack", "mismatch"),
            _sample("github", "match"),
            _sample("github", "mismatch"),
        )

        self._backend().list_across_teams(SLACK_AND_GITHUB, CrossTeamFilter())
        self.worker.drain()

        assert (
            _sample("slack", "match") - before[0],
            _sample("slack", "mismatch") - before[1],
            _sample("github", "match") - before[2],
            _sample("github", "mismatch") - before[3],
        ) == (0, 1, 0, 1)

    @parameterized.expand(
        [
            ("get_by_external_id",),
            ("list_of_every_team",),
            ("list_of_named_teams",),
            ("list_across_teams",),
        ]
    )
    def test_a_read_across_teams_reads_and_compares_no_secret(self, read: str) -> None:
        row = self._row("T1", sensitive_config={"access_token": "django-token"})
        self._mirror(self.fake, row, sensitive_config={"access_token": "service-token", "extra": "only-in-service"})
        backend = self._backend()
        before = _sample("slack", "match")

        {
            "get_by_external_id": lambda: backend.get_by_external_id(SLACK, external_id="T1", id=row.id),
            "list_of_every_team": lambda: backend.list(SLACK, RowFilter(external_id="T1")),
            "list_of_named_teams": lambda: backend.list(SLACK, RowFilter(team_ids=(self.team.id,))),
            "list_across_teams": lambda: backend.list_across_teams(SLACK, CrossTeamFilter()),
        }[read]()
        self.worker.drain()

        assert _sample("slack", "match") - before == 1
        assert [path for _method, path, _claims, _headers in self.stub.calls if "resolve" in path] == []


class TestConfiguredShadowBackend(SimpleTestCase):
    @parameterized.expand(
        [
            ("url_and_key", URL, "/keys/integrations.pem", ShadowReadBackend),
            ("no_key", URL, "", DjangoBackend),
            ("no_url", "", "/keys/integrations.pem", DjangoBackend),
            ("neither", "", "", DjangoBackend),
        ]
    )
    def test_django_gets_the_wrapper_only_where_the_service_is_configured(
        self, _name: str, url: str, key_path: str, expected: type
    ) -> None:
        with override_settings(
            INTEGRATIONS_STORAGE_BACKEND="django",
            CREDENTIALS_SERVICE_URL=url,
            CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH=key_path,
        ):
            backend = configured_backend()

        assert type(backend) is expected
        if isinstance(backend, ShadowReadBackend):
            assert type(backend.primary) is DjangoBackend

    def test_database_read_aliases_unwraps_the_wrapper(self) -> None:
        with use_backend(DjangoBackend()):
            plain = database_read_aliases()
        with use_backend(ShadowReadBackend(DjangoBackend(), FakeBackend)):
            wrapped = database_read_aliases()

        assert wrapped == plain
        assert wrapped != []
