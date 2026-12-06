import uuid
import datetime as dt
import threading
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any, NoReturn

import pytest
import time_machine
from unittest.mock import Mock, patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from posthog.models.organization import Organization
from posthog.models.team import Team

from products.aeo.backend import prompt_limit, runner
from products.aeo.backend.check_keywords import enrich_check_keywords, has_pending_keyword_rows
from products.aeo.backend.engine_settings import engine_schedule, list_engine_settings, update_engine_setting
from products.aeo.backend.engines import ENGINE_SPECS, AICreditsExhausted, CitationCheck, EngineSpec, build_check_fields
from products.aeo.backend.facade.contracts import (
    BrandKind,
    BrandSource,
    BrandStatus,
    CheckFrequency,
    CheckMode,
    EngineNotFoundError,
    EngineSettingUpdate,
)
from products.aeo.backend.models import (
    AEOBrand,
    AEOCheckCitation,
    AEOCheckKeyword,
    AEOCitationCheck,
    AEOKeyword,
    AEOPrompt,
    AEORun,
    AEORunStat,
)
from products.aeo.backend.runner import (
    period_day,
    revoke_closed_engines,
    run_citation_checks,
    run_period_day,
    seconds_until_gate_check,
    select_prompts,
)
from products.aeo.backend.seeding import PromptCandidate, upsert_prompts
from products.aeo.backend.test.factories import create_own_brand


@pytest.fixture
def team(db: None) -> Team:
    organization = Organization.objects.create(name="aeo test org")
    team = Team.objects.create(organization=organization, name="aeo test team")
    create_own_brand(team, "example.com")
    return team


def test_select_prompts_alternates_topics_and_rotates_to_least_recently_checked(team: Team) -> None:
    upsert_prompts(
        team,
        [
            *(PromptCandidate(text=f"replay question {i}?", source="imported", topic="Replay") for i in range(5)),
            PromptCandidate(text="flags question?", source="imported", topic="Flags"),
            PromptCandidate(text="untagged question?", source="imported"),
        ],
    )
    prompts = AEOPrompt.objects.for_team(team.id)
    prompts.filter(prompt="replay question 0?").update(last_checked_at=timezone.now())
    prompts.filter(prompt="flags question?").update(last_checked_at=timezone.now() - dt.timedelta(days=1))

    selected = [p.prompt for p in select_prompts(team, limit=4)]

    assert len(selected) == 4
    assert {p.split(" question")[0] for p in selected} == {"replay", "flags", "untagged"}
    assert "replay question 0?" not in selected


CHECKED_BEFORE = dt.datetime(2026, 10, 28, 11, 30, tzinfo=dt.UTC)


@pytest.mark.parametrize(
    "excluded",
    [
        {"active": False},
        {"archived_at": dt.datetime(2026, 1, 1, tzinfo=dt.UTC)},
        {"last_checked_at": CHECKED_BEFORE + dt.timedelta(seconds=1)},
    ],
    ids=["inactive", "archived", "checked_inside_the_recheck_window"],
)
def test_select_prompts_skips_inactive_archived_and_recently_checked_prompts(team: Team, excluded: dict) -> None:
    upsert_prompts(team, [PromptCandidate(text=f"q{i}?", source="imported") for i in range(3)])
    prompts = AEOPrompt.objects.for_team(team.id)
    prompts.filter(prompt="q1?").update(**excluded)
    prompts.filter(prompt="q2?").update(last_checked_at=CHECKED_BEFORE - dt.timedelta(seconds=1))

    selected = select_prompts(team, limit=10, checked_before=CHECKED_BEFORE)

    assert sorted(p.prompt for p in selected) == ["q0?", "q2?"]


@pytest.mark.parametrize(
    "now, expected",
    [
        (dt.datetime(2026, 10, 29, 6, 59, tzinfo=dt.UTC), dt.datetime(2026, 10, 28, 7, 0, tzinfo=dt.UTC)),
        (dt.datetime(2026, 10, 29, 7, 0, tzinfo=dt.UTC), dt.datetime(2026, 10, 29, 7, 0, tzinfo=dt.UTC)),
        (dt.datetime(2026, 10, 29, 23, 30, tzinfo=dt.UTC), dt.datetime(2026, 10, 29, 7, 0, tzinfo=dt.UTC)),
    ],
    ids=["before_boundary", "at_boundary", "late_evening"],
)
def test_run_day_start_is_the_latest_boundary_at_or_before_now(now: dt.datetime, expected: dt.datetime) -> None:
    assert runner.run_day_start(now) == expected


class _StubEngine:
    name = "stub-engine"
    model = "stub"
    mode = CheckMode.WEB_SEARCH

    def __init__(self) -> None:
        self.calls = 0

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        self.calls += 1
        return CitationCheck(engine=self.name, model=self.model, cited_urls=["https://docs.example.com/guide"])


@pytest.mark.parametrize("via_child_environment", [False, True])
@pytest.mark.parametrize("concurrency", [1, 4])
def test_run_records_checks_and_rotates_without_a_team_scope(
    team: Team, settings, via_child_environment: bool, concurrency: int
) -> None:
    settings.AEO_RUN_CONCURRENCY = concurrency
    runner_team = (
        Team.objects.create(organization=team.organization, name="child env", parent_team=team)
        if via_child_environment
        else team
    )
    upsert_prompts(
        runner_team, [PromptCandidate(text=f"q{i}?", source="imported", topic=f"t{i % 2}") for i in range(4)]
    )

    AEOPrompt.objects.for_team(team.id).filter(prompt="q0?").update(current_version=3)
    keyword = AEOKeyword.objects.for_team(team.id).create(team=team, keyword="q1")

    with time_machine.travel(dt.datetime(2026, 10, 29, 12, 0, tzinfo=dt.UTC), tick=False):
        first, _ = run_citation_checks(runner_team, engines=[_StubEngine()], limit=2)
        second, _ = run_citation_checks(runner_team, engines=[_StubEngine()], limit=2)
        resumed, _ = run_citation_checks(runner_team, engines=[_StubEngine()], limit=2)

    assert (first.rows_written, second.rows_written) == (2, 2)
    assert (resumed.prompts, resumed.rows_written, resumed.error) == (
        0,
        0,
        "nothing due: every active prompt was checked since 2026-10-29T07:00:00+00:00",
    )
    checks = AEOCitationCheck.objects.for_team(team.id)
    assert checks.filter(cited=True).count() == 4
    assert {c.prompt_topic for c in checks} == {"t0", "t1"}
    assert len({c.prompt_id for c in checks}) == 4
    assert sorted((c.prompt_text, c.prompt_version) for c in checks) == [("q0?", 3), ("q1?", 1), ("q2?", 1), ("q3?", 1)]
    cited = AEOCheckCitation.objects.for_team(team.id).values_list("citation_check_id", "created_at")
    assert set(cited) == {(c.id, c.created_at) for c in checks}
    keyword_rows = AEOCheckKeyword.objects.for_team(team.id).values_list("citation_check_id", "keyword_id", "in_prompt")
    assert set(keyword_rows) == {(checks.get(prompt_text="q1?").id, keyword.id, True)}
    # Each recorded run ends with its stats written, so a read can sum them without the checks.
    runs = AEORun.objects.for_team(team.id)
    assert {run.run_id for run in runs} == {c.run_id for c in checks}
    assert all(run.ended_at and run.stats_written_at for run in runs)
    assert sum(AEORunStat.objects.for_team(team.id).filter(brand_id__isnull=True).values_list("checks", flat=True)) == 4


def test_a_keyword_write_that_failed_with_the_run_is_recovered_by_the_keyword_pass(team: Team) -> None:
    upsert_prompts(team, [PromptCandidate(text="q1?", source="imported")])
    keyword = AEOKeyword.objects.for_team(team.id).create(team=team, keyword="q1", history_matched_at=timezone.now())

    with patch.object(runner, "write_check_keywords", side_effect=RuntimeError("keyword write failed")):
        run_citation_checks(team, engines=[_StubEngine()])

    check = AEOCitationCheck.objects.for_team(team.id).get()
    assert not AEOCheckKeyword.objects.for_team(team.id).exists()
    assert has_pending_keyword_rows(team.id)

    enrich_check_keywords(team.id)

    keyword_rows = AEOCheckKeyword.objects.for_team(team.id).values_list("citation_check_id", "keyword_id", "in_prompt")
    assert set(keyword_rows) == {(check.id, keyword.id, True)}
    assert not has_pending_keyword_rows(team.id)


@pytest.mark.parametrize("own_brand_status", [None, BrandStatus.IGNORED], ids=["no_own_brand", "own_brand_ignored"])
def test_a_team_without_an_own_brand_is_skipped_before_any_engine_call(
    team: Team, own_brand_status: BrandStatus | None
) -> None:
    other = Team.objects.create(organization=team.organization, name="no own brand")
    if own_brand_status is not None:
        AEOBrand.objects.for_team(other.id).create(
            team=other,
            name="Example",
            domain="example.org",
            kind=BrandKind.OWN,
            status=own_brand_status,
            source=BrandSource.MANUAL,
        )
    upsert_prompts(other, [PromptCandidate(text="q?", source="imported")])
    engine = _StubEngine()

    summary, checks = run_citation_checks(other, engines=[engine])

    assert (engine.calls, checks, summary.run_id, summary.prompts) == (0, [], None, 0)
    assert summary.error is not None and "kind 'own'" in summary.error
    assert not AEOCitationCheck.objects.for_team(other.id).exists()


@pytest.mark.parametrize("requested", [None, 3], ids=["scheduled_run", "explicit_limit"])
def test_a_run_checks_no_more_prompts_than_the_project_may_track(team: Team, requested: int | None) -> None:
    upsert_prompts(team, [PromptCandidate(text=f"q{i}?", source="imported", topic=f"t{i % 2}") for i in range(4)])
    prompt_limit.set_max_active_prompts(team.id, 2)

    summary, _ = run_citation_checks(team, engines=[_StubEngine()], limit=requested)

    assert summary.prompts == 2
    assert AEOCitationCheck.objects.for_team(team.id).count() == 2


class _CrashingEngine(_StubEngine):
    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        if prompt == "q1?":
            raise RuntimeError("unexpected engine bug")
        return super().run(prompt, trace_id=trace_id, custom_properties=custom_properties)


def test_one_prompt_crashing_does_not_end_the_run(team: Team, settings) -> None:
    settings.AEO_RUN_CONCURRENCY = 2
    settings.AEO_MAX_PROMPTS_PER_RUN = 3
    upsert_prompts(team, [PromptCandidate(text=f"q{i}?", source="imported", topic="t") for i in range(3)])

    summary, _ = run_citation_checks(team, engines=[_CrashingEngine()])

    assert (summary.prompts, summary.rows_written, summary.engine_failures) == (3, 2, 1)
    assert sorted(AEOCitationCheck.objects.for_team(team.id).values_list("prompt_text", flat=True)) == ["q0?", "q2?"]


class _FailingEngine(_StubEngine):
    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        if prompt == "q1?":
            return CitationCheck(engine=self.name, model=self.model, error="HTTPError: status=429")
        return super().run(prompt, trace_id=trace_id, custom_properties=custom_properties)


def test_a_prompt_every_engine_failed_on_stays_unchecked(team: Team, settings) -> None:
    settings.AEO_RUN_CONCURRENCY = 2
    upsert_prompts(team, [PromptCandidate(text=f"q{i}?", source="imported", topic="t") for i in range(2)])

    summary, _ = run_citation_checks(team, engines=[_FailingEngine()])

    assert (summary.rows_written, summary.engine_failures) == (2, 1)
    last_checked = dict(AEOPrompt.objects.for_team(team.id).values_list("prompt", "last_checked_at"))
    assert last_checked["q0?"] is not None
    assert last_checked["q1?"] is None


class _BilledFailureEngine(_StubEngine):
    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        self.calls += 1
        return CitationCheck(engine=self.name, model=self.model, error="no_answer", cost_usd=0.004)


def test_a_billed_failure_counts_as_the_days_check(team: Team) -> None:
    upsert_prompts(team, [PromptCandidate(text="q?", source="imported")])
    engine = _BilledFailureEngine()

    with time_machine.travel(dt.datetime(2026, 10, 29, 12, 0, tzinfo=dt.UTC), tick=False):
        run_citation_checks(team, engines=[engine])
        later, _ = run_citation_checks(team, engines=[engine])

    assert engine.calls == 1
    assert later.prompts == 0
    assert list(AEOCitationCheck.objects.for_team(team.id).values_list("check_failed", "cost_usd")) == [(True, 0.004)]


FLAG = "aeo-test-flagged-engine"


class _FlaggedStubEngine(_StubEngine):
    name = "flagged-engine"

    def __init__(self) -> None:
        super().__init__()
        self.revoked = False

    def revoke(self) -> None:
        self.revoked = True


@pytest.fixture
def flagged_engine() -> Iterator[_FlaggedStubEngine]:
    engine = _FlaggedStubEngine()
    spec = EngineSpec(
        engine=engine.name,
        mode=CheckMode.WEB_SEARCH,
        default_enabled=False,
        build=lambda: engine,
        is_configured=lambda: True,
        feature_flag=FLAG,
    )
    with (
        patch("products.aeo.backend.engine_settings.ENGINE_SPECS", (*ENGINE_SPECS, spec)),
        patch.dict("products.aeo.backend.engine_settings.ENGINE_SPECS_BY_ID", {spec.engine: spec}),
        patch("products.aeo.backend.engines.resolve_ai_gateway_config", return_value=None),
    ):
        yield engine


def _in_flag(on: bool):
    return patch("products.aeo.backend.engine_settings.feature_enabled_or_false", return_value=on)


@pytest.mark.parametrize(
    "flag_on, engine_on, calls",
    [
        pytest.param(False, True, 0, id="flag_off_with_the_engine_turned_on_before"),
        pytest.param(True, None, 0, id="flag_on_with_the_engine_left_at_its_default"),
        pytest.param(True, False, 0, id="flag_on_with_the_engine_turned_off"),
        pytest.param(True, True, 1, id="flag_on_with_the_engine_turned_on"),
    ],
)
def test_a_run_calls_a_flagged_engine_only_when_turned_on_inside_its_flag(
    team: Team, flagged_engine: _FlaggedStubEngine, flag_on: bool, engine_on: bool | None, calls: int
) -> None:
    upsert_prompts(team, [PromptCandidate(text="q?", source="imported")])
    if engine_on is not None:
        with _in_flag(True):
            update_engine_setting(team.id, flagged_engine.name, EngineSettingUpdate(enabled=engine_on))

    with _in_flag(flag_on):
        run_citation_checks(team)

    assert flagged_engine.calls == calls


@pytest.mark.parametrize(
    "flag",
    [
        pytest.param({"return_value": False}, id="outside_the_flag"),
        pytest.param({"side_effect": Exception("flags down")}, id="flag_that_cannot_be_read"),
    ],
)
def test_outside_its_flag_an_engine_is_not_listed_and_cannot_be_turned_on(
    team: Team, flagged_engine: _FlaggedStubEngine, flag: dict[str, Any]
) -> None:
    with patch("products.aeo.backend.engine_settings.feature_enabled_or_false", **flag):
        listed = {setting.engine for setting in list_engine_settings(team.id)}
        with pytest.raises(EngineNotFoundError):
            update_engine_setting(team.id, flagged_engine.name, EngineSettingUpdate(enabled=True))
    with _in_flag(True):
        inside = {setting.engine: setting.enabled for setting in list_engine_settings(team.id)}

    assert flagged_engine.name not in listed
    assert inside[flagged_engine.name] is False


@pytest.mark.parametrize("from_child_environment", [False, True], ids=["project", "child_environment"])
def test_the_flag_is_read_for_the_project_and_its_organization(
    team: Team, flagged_engine: _FlaggedStubEngine, from_child_environment: bool
) -> None:
    caller = (
        Team.objects.create(organization=team.organization, name="child env", parent_team=team)
        if from_child_environment
        else team
    )
    with _in_flag(True) as flag:
        list_engine_settings(caller.id)

    # Other flagged engines read their own flags too, in no fixed order, so find this flag's read.
    read = next(call for call in flag.call_args_list if call.args[0] == FLAG)
    assert read.args == (FLAG, str(team.uuid))
    assert read.kwargs["groups"] == {"organization": str(team.organization_id), "project": str(team.id)}


@pytest.mark.parametrize(
    "flag_on, engine_on, organization, revoked",
    [
        pytest.param(True, True, {}, False, id="still_allowed"),
        pytest.param(False, True, {}, True, id="flag_pulled_during_the_run"),
        pytest.param(True, False, {}, True, id="engine_turned_off_during_the_run"),
        pytest.param(True, True, {"is_ai_data_processing_approved": False}, True, id="ai_approval_withdrawn"),
        pytest.param(True, True, {"is_pending_deletion": True}, True, id="organization_being_deleted"),
    ],
)
def test_a_run_revokes_an_engine_its_gate_closed_on(
    team: Team,
    flagged_engine: _FlaggedStubEngine,
    flag_on: bool,
    engine_on: bool,
    organization: dict[str, bool],
    revoked: bool,
) -> None:
    with _in_flag(True):
        update_engine_setting(team.id, flagged_engine.name, EngineSettingUpdate(enabled=engine_on))
    for field, value in organization.items():
        setattr(team.organization, field, value)
    team.organization.save()

    with _in_flag(flag_on):
        revoke_closed_engines(team, [flagged_engine])

    assert flagged_engine.revoked is revoked


@pytest.mark.parametrize(
    "organization",
    [{"is_ai_data_processing_approved": False}, {"is_active": False}, {"is_pending_deletion": True}],
    ids=["no_ai_approval", "inactive", "being_deleted"],
)
def test_a_run_started_by_hand_sends_nothing_the_organization_does_not_allow(
    team: Team, organization: dict[str, bool]
) -> None:
    upsert_prompts(team, [PromptCandidate(text="q?", source="imported")])
    engine = _StubEngine()
    for field, value in organization.items():
        setattr(team.organization, field, value)
    team.organization.save()

    summary, checks = run_citation_checks(team, engines=[engine], record=False)

    assert engine.calls == 0 and checks == [] and summary.error is not None


def test_a_run_revokes_every_engine_when_its_gate_cannot_be_read(
    team: Team, flagged_engine: _FlaggedStubEngine
) -> None:
    with patch("products.aeo.backend.runner.list_engine_settings", side_effect=Exception("database down")):
        revoke_closed_engines(team, [flagged_engine])

    assert flagged_engine.revoked is True


def test_a_flagged_engine_a_run_cannot_revoke_never_runs(team: Team) -> None:
    engine = _StubEngine()
    spec = EngineSpec(
        engine="unrevocable-engine",
        mode=CheckMode.WEB_SEARCH,
        default_enabled=True,
        build=lambda: engine,
        is_configured=lambda: True,
        feature_flag=FLAG,
    )
    upsert_prompts(team, [PromptCandidate(text="q?", source="imported")])
    with (
        patch("products.aeo.backend.engine_settings.ENGINE_SPECS", (spec,)),
        patch.dict("products.aeo.backend.engine_settings.ENGINE_SPECS_BY_ID", {spec.engine: spec}),
        _in_flag(True),
    ):
        run_citation_checks(team)

    assert engine.calls == 0


@pytest.mark.parametrize("elapsed, wait", [(0, 30), (29, 1), (30, 0), (45, 0)])
def test_a_run_never_waits_past_the_next_gate_check(elapsed: float, wait: float) -> None:
    with patch("products.aeo.backend.runner.time.monotonic", return_value=1000 + elapsed):
        assert seconds_until_gate_check(1000) == wait


class _BlockingEngine(_StubEngine):
    """Holds every check until the test releases it, so the test decides which prompts are in flight."""

    def __init__(self, workers: int) -> None:
        super().__init__()
        self.prompts: list[str] = []
        self.threads: set[threading.Thread] = set()
        self.all_workers_busy = threading.Barrier(workers + 1)
        self.release = threading.Event()

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        self.prompts.append(prompt)
        self.threads.add(threading.current_thread())
        # Only the first wave meets at the barrier; a prompt picked up after the release runs through.
        if not self.release.is_set():
            self.all_workers_busy.wait(timeout=5)
            self.release.wait(timeout=5)
        return super().run(prompt, trace_id=trace_id, custom_properties=custom_properties)


class _DownEngine(_StubEngine):
    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        self.calls += 1
        raise RuntimeError("engine down")


@pytest.mark.parametrize("engine_factory", [_StubEngine, _DownEngine], ids=["answers", "down"])
def test_a_stopped_run_records_what_it_paid_for_and_reports_the_stop(
    team: Team, settings, engine_factory: type
) -> None:
    settings.AEO_RUN_CONCURRENCY = 1
    upsert_prompts(team, [PromptCandidate(text=f"q{i}?", source="imported", topic="t") for i in range(4)])
    stop = threading.Event()
    stop.set()
    engine = engine_factory()

    summary, _ = run_citation_checks(team, engines=[engine], stop=stop)

    # A worker may pick the next queued prompt before the stop cancels it, so the count is not
    # fixed; what must hold is that nothing paid for is discarded and the stop is reported.
    assert summary.error == "stopped: the run lease was lost or a stop was requested"
    expected_rows = 0 if isinstance(engine, _DownEngine) else engine.calls
    assert summary.rows_written == expected_rows
    assert AEOCitationCheck.objects.for_team(team.id).count() == expected_rows


def test_a_stopped_run_revokes_its_engines_so_no_new_call_starts(
    team: Team, flagged_engine: _FlaggedStubEngine
) -> None:
    upsert_prompts(team, [PromptCandidate(text="q?", source="imported")])
    stop = threading.Event()
    stop.set()

    run_citation_checks(team, engines=[flagged_engine], stop=stop)

    assert flagged_engine.revoked is True


class _OutOfCreditsAfterFirstEngine(_StubEngine):
    name = "credits-engine"

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        if prompt != "q0?":
            raise AICreditsExhausted("credit_bucket_exhausted:ai_credits")
        return super().run(prompt, trace_id=trace_id, custom_properties=custom_properties)


def test_running_out_of_credits_stops_the_run_and_keeps_the_answers_already_paid_for(team: Team, settings) -> None:
    settings.AEO_RUN_CONCURRENCY = 1
    upsert_prompts(team, [PromptCandidate(text=f"q{i}?", source="imported", topic="t") for i in range(4)])
    answering = _StubEngine()

    summary, _ = run_citation_checks(team, engines=[answering, _OutOfCreditsAfterFirstEngine()])

    assert summary.error == "stopped: the organization is out of AI credits"
    checks = AEOCitationCheck.objects.for_team(team.id)
    assert not checks.filter(check_failed=True).exists()
    assert checks.filter(engine="credits-engine").count() == 1
    assert checks.filter(engine="stub-engine").count() == answering.calls


def test_a_stopped_run_keeps_the_results_of_the_checks_already_running(team: Team, settings) -> None:
    settings.AEO_RUN_CONCURRENCY = 2
    upsert_prompts(team, [PromptCandidate(text=f"q{i}?", source="imported", topic="t") for i in range(3)])
    engine = _BlockingEngine(workers=2)
    stop = threading.Event()
    stop.set()

    def release_once_both_workers_are_busy() -> None:
        engine.all_workers_busy.wait(timeout=5)
        engine.release.set()

    threading.Thread(target=release_once_both_workers_are_busy).start()
    summary, _ = run_citation_checks(team, engines=[engine], stop=stop)

    assert len(engine.prompts) >= 2
    assert summary.rows_written == len(engine.prompts)
    assert AEOCitationCheck.objects.for_team(team.id).count() == len(engine.prompts)


def test_an_interrupted_run_does_not_start_the_queued_prompts(team: Team, settings, monkeypatch) -> None:
    settings.AEO_RUN_CONCURRENCY = 2
    upsert_prompts(team, [PromptCandidate(text=f"q{i}?", source="imported", topic="t") for i in range(5)])
    engine = _BlockingEngine(workers=2)

    def interrupt_once_every_worker_is_busy(*args: object, **kwargs: object) -> NoReturn:
        # Stands in for a Celery soft time limit landing while the run waits on its workers.
        engine.all_workers_busy.wait(timeout=5)
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "wait", interrupt_once_every_worker_is_busy)

    with pytest.raises(KeyboardInterrupt):
        run_citation_checks(team, engines=[engine])
    engine.release.set()
    for thread in engine.threads:
        thread.join(timeout=5)

    assert len(engine.prompts) == 2
    assert len(set(engine.prompts)) == 2


def test_dropping_the_queue_leaves_only_running_checks_to_drain() -> None:
    pool = ThreadPoolExecutor(max_workers=1)
    gate = threading.Event()

    def hold_the_only_worker() -> None:
        gate.wait(timeout=5)

    def never_started() -> None:
        return None

    running = pool.submit(hold_the_only_worker)
    queued = [pool.submit(never_started) for _ in range(2)]

    remaining = runner._drop_queued(pool, {running, *queued})
    gate.set()
    finished, still_pending = wait(remaining, timeout=5)

    assert remaining == {running}
    assert all(future.cancelled() for future in queued)
    assert (finished, still_pending) == ({running}, set())


@pytest.mark.parametrize("answered", [True, False], ids=["answered", "every_engine_failed"])
def test_a_prompt_recorded_by_another_run_is_not_recorded_twice(team: Team, answered: bool) -> None:
    upsert_prompts(team, [PromptCandidate(text="q0?", source="imported")])
    prompt = AEOPrompt.objects.for_team(team.id).get()
    checked_before = timezone.now() - dt.timedelta(hours=1)
    check = (
        CitationCheck(engine="stub-engine", model="stub", cited_urls=["https://docs.example.com/guide"])
        if answered
        else CitationCheck(engine="stub-engine", model="stub", error="engine down")
    )
    fields = [
        build_check_fields(
            check=check,
            run_id=str(uuid.uuid4()),
            prompt_id=str(prompt.id),
            prompt_text=prompt.prompt,
            prompt_source=prompt.prompt_source,
            prompt_hash=prompt.prompt_hash,
            target_domains=["posthog.com"],
        )
    ]

    with CaptureQueriesContext(connection) as queries:
        first = runner._record_prompt_checks(
            team, team.id, "run-a", prompt, fields, checked_before, daily_names=frozenset({"stub-engine"})
        )
    second = runner._record_prompt_checks(
        team, team.id, "run-b", prompt, fields, checked_before, daily_names=frozenset({"stub-engine"})
    )

    assert (first, second) == ("written", "superseded")
    assert AEOCitationCheck.objects.for_team(team.id).count() == 1
    # Two runs writing the same prompt at once must serialize on its row; this is the only
    # observable trace of that lock short of a multi-connection test.
    assert any("FOR UPDATE" in query["sql"] for query in queries.captured_queries)


def test_weekly_day_spreads_prompts_evenly_and_never_moves() -> None:
    days = Counter(runner.weekly_day(uuid.UUID(int=i * 7919)) for i in range(7000))

    assert sorted(days) == list(range(7))
    assert all(900 <= count <= 1100 for count in days.values())
    assert runner.weekly_day(uuid.UUID("01a1c3ba-8f9e-0000-1f4c-02a77e57ae01")) == 4


class _NoSearchEngine(_StubEngine):
    name = "stub-no-search"
    mode = CheckMode.NO_SEARCH

    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        self.calls += 1
        return CitationCheck(engine=self.name, model=self.model, mode=self.mode, answer_text="PostHog, from memory.")


class _FailsFirstOnQ0(_StubEngine):
    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        if prompt == "q0?" and not getattr(self, "failed_once", False):
            self.failed_once = True
            return CitationCheck(engine=self.name, model=self.model, error="HTTPError: status=503")
        return super().run(prompt, trace_id=trace_id, custom_properties=custom_properties)


class _NoSearchFailsFirstOnQ0(_NoSearchEngine):
    def run(self, prompt: str, *, trace_id: str, custom_properties: dict[str, str]) -> CitationCheck:
        if prompt == "q0?" and not getattr(self, "failed_once", False):
            self.failed_once = True
            self.calls += 1
            return CitationCheck(engine=self.name, model=self.model, mode=self.mode, error="HTTPError: status=503")
        return super().run(prompt, trace_id=trace_id, custom_properties=custom_properties)


@pytest.mark.parametrize(
    "weekly,daily,flaky",
    [(True, True, False), (False, True, False), (True, False, False), (True, False, True)],
    ids=["weekly", "daily_only", "weekly_only", "weekly_only_retries_a_failure"],
)
def test_weekly_checks_run_on_the_rotation_day_once_across_resumed_runs(
    team: Team, settings, weekly: bool, daily: bool, flaky: bool
) -> None:
    settings.AEO_RUN_CONCURRENCY = 2
    upsert_prompts(team, [PromptCandidate(text=f"q{i}?", source="imported", topic="t") for i in range(14)])
    prompts = {p.prompt: p.id for p in AEOPrompt.objects.for_team(team.id)}
    weekday = runner.weekly_day(prompts["q0?"])
    due = {text for text, prompt_id in prompts.items() if runner.weekly_day(prompt_id) == weekday}
    # 2026-11-02 is a Monday, so this lands on q0's rotation day, after the 07:00 UTC run-day start.
    run_day = dt.datetime(2026, 11, 2, 12, 0, tzinfo=dt.UTC) + dt.timedelta(days=weekday)
    web_search = _FailsFirstOnQ0()
    no_search = _NoSearchFailsFirstOnQ0() if flaky else _NoSearchEngine()

    with time_machine.travel(run_day, tick=False):
        for _ in range(3):
            run_citation_checks(
                team, engines=[web_search] if daily else [], weekly_engines=[no_search] if weekly else []
            )

    checks = AEOCitationCheck.objects.for_team(team.id)
    no_search_rows = checks.filter(engine=no_search.name, check_failed=False)
    assert sorted(no_search_rows.values_list("prompt_text", flat=True)) == (sorted(due) if weekly else [])
    # A failed weekly check leaves the engine due, so a later dispatch of the same run day retries it.
    assert no_search.calls == (len(due) + flaky if weekly else 0)
    assert not no_search_rows.filter(cited=True).exists()
    assert checks.filter(engine=web_search.name, check_failed=False).count() == (14 if daily else 0)
    # A prompt with no engine due today is still claimed, so later dispatches do not select it again.
    assert not AEOPrompt.objects.for_team(team.id).filter(last_checked_at__isnull=True).exists()


def test_a_resumed_prompt_keeps_the_no_search_checks_another_dispatch_recorded(team: Team) -> None:
    upsert_prompts(team, [PromptCandidate(text="q0?", source="imported")])
    prompt = AEOPrompt.objects.for_team(team.id).get()
    checked_before = timezone.now() - dt.timedelta(hours=1)

    def fields(check: CitationCheck) -> dict[str, Any]:
        return build_check_fields(
            check=check,
            run_id=str(uuid.uuid4()),
            prompt_id=str(prompt.id),
            prompt_text=prompt.prompt,
            prompt_source=prompt.prompt_source,
            prompt_hash=prompt.prompt_hash,
            target_domains=["posthog.com"],
        )

    no_search = fields(CitationCheck(engine="stub-no-search", model="stub", mode=CheckMode.NO_SEARCH, answer_text="a"))
    web_failed = fields(CitationCheck(engine="stub-engine", model="stub", error="engine down"))
    web_answered = fields(CitationCheck(engine="stub-engine", model="stub", cited_urls=["https://posthog.com/a"]))

    daily = frozenset({"stub-engine"})
    first = runner._record_prompt_checks(
        team, team.id, "run-a", prompt, [web_failed, no_search], checked_before, daily_names=daily
    )
    second = runner._record_prompt_checks(
        team, team.id, "run-b", prompt, [web_answered, no_search], checked_before, daily_names=daily
    )

    assert (first, second) == ("written", "written")
    checks = AEOCitationCheck.objects.for_team(team.id)
    assert (checks.filter(mode=CheckMode.NO_SEARCH).count(), checks.count()) == (1, 3)


@pytest.mark.parametrize("period", [3, 7])
def test_a_spread_engine_checks_each_prompt_once_per_period(period: int) -> None:
    prompt_ids = [uuid.UUID(int=i) for i in range(30)]
    start = dt.datetime(2026, 11, 23, 3, tzinfo=dt.UTC)
    days = [start + dt.timedelta(days=offset) for offset in range(period)]

    due_days = {
        prompt_id: [day for day in days if period_day(prompt_id, period) == run_period_day(day, period)]
        for prompt_id in prompt_ids
    }

    assert all(len(due) == 1 for due in due_days.values())
    if period == 7:
        assert all(run_period_day(day, 7) == day.weekday() for day in days)


def test_an_engine_set_to_every_72_hours_runs_on_a_three_day_period(team: Team) -> None:
    with patch("products.aeo.backend.engines.resolve_ai_gateway_config", return_value=Mock(url="u", api_key="k")):
        update_engine_setting(team.id, "claude-web-search", EngineSettingUpdate(frequency=CheckFrequency.EVERY_3_DAYS))
        schedule = engine_schedule(team.id)

    assert "claude-web-search" not in [engine.name for engine in schedule.daily]
    assert schedule.periods["claude-web-search"] == 3
