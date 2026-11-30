import uuid
import datetime as dt
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.db import OperationalError, connection

from parameterized import parameterized

from posthog.models.scoping import team_scope

from products.aeo.backend import catalog, run_stats
from products.aeo.backend.catalog import recompute_own_citations
from products.aeo.backend.check_brands import enrich_check_brands, has_stale_brands
from products.aeo.backend.facade.api import (
    get_prompt_set_movers,
    get_prompt_set_overview,
    get_prompt_set_rankings,
    update_brand,
)
from products.aeo.backend.facade.contracts import BrandedSegment, BrandKind, BrandStatus, BrandUpdate, CheckMode
from products.aeo.backend.models import AEOBrand, AEOCheckBrand, AEOCitationCheck, AEOPrompt, AEORun, AEORunStat
from products.aeo.backend.run_stats import (
    has_pending_run_stats,
    register_run,
    request_open_run_stats,
    rollup_run,
    write_pending_run_stats,
)
from products.aeo.backend.stored_results import stored_result
from products.aeo.backend.tasks import tasks
from products.aeo.backend.test.factories import create_brand, create_own_brand, store_what_the_runner_stores
from products.aeo.backend.topics import rename_topic

STAT_FIELDS = (
    "day",
    "engine",
    "topic",
    "branded",
    "brand_id",
    "checks",
    "failed",
    "cited",
    "mentioned",
    "own_mentioned",
    "position_sum",
    "position_count",
)


class RunStatsTestCase(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.team.timezone = "America/New_York"
        self.team.save()
        create_own_brand(self.team, "acme.com")
        self.rival = create_brand(self.team, "rival")
        self.run_id = str(uuid.uuid4())

    def _check(
        self,
        *,
        at: dt.datetime,
        topic: str = "Pricing",
        engine: str = "exa-answer",
        failed: bool = False,
        cited: bool = False,
        position: int | None = None,
        text: str = "acme beats rival",
        cited_urls: list[str] | None = None,
        mode: CheckMode = CheckMode.WEB_SEARCH,
        prompt: AEOPrompt | None = None,
        run_id: str | None = None,
    ) -> uuid.UUID:
        label = uuid.uuid4().hex
        with team_scope(self.team.pk):
            prompt = prompt or AEOPrompt.objects.create(
                team=self.team, prompt=f"q {label}", prompt_hash=label, prompt_source=AEOPrompt.Source.MANUAL
            )
            check = AEOCitationCheck.objects.create(
                team=self.team,
                prompt=prompt,
                run_id=run_id or self.run_id,
                prompt_text=prompt.prompt,
                prompt_source=prompt.prompt_source,
                prompt_hash=prompt.prompt_hash,
                prompt_topic=topic,
                engine=engine,
                model=engine,
                mode=mode,
                check_failed=failed,
                cited=cited,
                cited_urls=cited_urls or [],
                target_best_position=position,
                names_brand=None if failed else "acme" in text,
                answer_text=text,
            )
            AEOCitationCheck.objects.for_team(self.team.pk).filter(id=check.id).update(created_at=at)
        store_what_the_runner_stores(check.id)
        return check.id

    def _prompt(self, text: str, topic: str = "Pricing") -> AEOPrompt:
        with team_scope(self.team.pk):
            return AEOPrompt.objects.create(
                team=self.team, prompt=text, prompt_hash=text, prompt_source=AEOPrompt.Source.MANUAL, topic=topic
            )

    def _stats(self) -> set[tuple]:
        return set(AEORunStat.objects.for_team(self.team.pk).values_list(*STAT_FIELDS))


class TestRunStats(RunStatsTestCase):
    def test_a_runs_stats_count_its_web_search_checks_and_brand_rows_and_a_second_write_changes_nothing(self) -> None:
        late_evening = dt.datetime(2026, 11, 10, 3, tzinfo=dt.UTC)
        afternoon = dt.datetime(2026, 11, 10, 15, tzinfo=dt.UTC)
        self._check(at=late_evening, cited=True, position=2, prompt=self._prompt("does acme track events"))
        self._check(at=afternoon, topic="pricing")
        self._check(at=afternoon, failed=True)
        self._check(at=afternoon, mode=CheckMode.NO_SEARCH)
        own_brand = AEOBrand.objects.for_team(self.team.pk).get(domain="acme.com").id

        with self.captureOnCommitCallbacks(execute=True):
            rollup_run(self.team.pk, self.run_id)
            rollup_run(self.team.pk, self.run_id)

        nov_9, nov_10 = dt.date(2026, 11, 9), dt.date(2026, 11, 10)
        assert self._stats() == {
            (nov_9, "exa-answer", "Pricing", True, None, 1, 0, 1, 1, 1, 2, 1),
            (nov_10, "exa-answer", "pricing", False, None, 1, 0, 0, 1, 1, 0, 0),
            (nov_10, "exa-answer", "Pricing", False, None, 1, 1, 0, 0, 0, 0, 0),
            (nov_9, "exa-answer", "Pricing", True, own_brand, 0, 0, 0, 1, 0, 0, 0),
            (nov_9, "exa-answer", "Pricing", True, self.rival, 0, 0, 0, 1, 0, 0, 0),
            (nov_10, "exa-answer", "pricing", False, own_brand, 0, 0, 0, 1, 0, 0, 0),
            (nov_10, "exa-answer", "pricing", False, self.rival, 0, 0, 0, 1, 0, 0, 0),
        }
        assert not has_pending_run_stats(self.team.pk)

    def _newco_check(self) -> None:
        self._check(
            at=dt.datetime(2026, 11, 10, 15, tzinfo=dt.UTC),
            text="newco beats rival",
            cited_urls=["https://newco.com/pricing"],
            prompt=self._prompt("is newco any good"),
        )
        rollup_run(self.team.pk, self.run_id)

    @parameterized.expand([("brand_pass",), ("reconcile",), ("topic_rename",)])
    def test_a_pass_that_changes_a_runs_checks_asks_for_its_stats_again(self, change: str) -> None:
        self._newco_check()

        if change == "brand_pass":
            newco = create_brand(self.team, "newco")
            enrich_check_brands(self.team.pk)
        elif change == "reconcile":
            create_own_brand(self.team, "newco.com")
            recompute_own_citations(self.team.pk)
        else:
            rename_topic(self.team.pk, "Pricing", "Cost")
        assert has_pending_run_stats(self.team.pk)
        write_pending_run_stats(self.team.pk)

        stats = AEORunStat.objects.for_team(self.team.pk)
        if change == "brand_pass":
            assert stats.filter(brand_id=newco, mentioned=1).exists()
        elif change == "reconcile":
            row = stats.get(brand_id__isnull=True)
            assert (row.cited, row.branded) == (1, True)
        else:
            assert set(stats.values_list("topic", flat=True)) == {"Cost"}
        assert not has_pending_run_stats(self.team.pk)

    def test_a_stats_write_right_after_the_reconcile_asks_sees_the_new_branded_split(self) -> None:
        self._newco_check()
        create_own_brand(self.team, "newco.com")
        real_request, real_request_all = catalog.request_run_stats, catalog.request_all_run_stats

        # A stats write that starts the moment the reconcile asks, as the stats pass or a run's last step can.
        def request_then_write(team_id: int, run_ids) -> None:
            real_request(team_id, list(run_ids))
            write_pending_run_stats(team_id)

        def request_all_then_write(team_id: int) -> None:
            real_request_all(team_id)
            write_pending_run_stats(team_id)

        with (
            patch.object(catalog, "request_run_stats", side_effect=request_then_write),
            patch.object(catalog, "request_all_run_stats", side_effect=request_all_then_write),
        ):
            recompute_own_citations(self.team.pk)
        write_pending_run_stats(self.team.pk)

        assert AEORunStat.objects.for_team(self.team.pk).get(brand_id__isnull=True).branded is True

    def test_a_brand_page_whose_stats_request_fails_is_not_committed(self) -> None:
        self._newco_check()
        newco = create_brand(self.team, "newco")

        with (
            patch.object(run_stats, "_stamp_requested", side_effect=OperationalError("connection lost")),
            pytest.raises(OperationalError),
        ):
            enrich_check_brands(self.team.pk)

        assert not AEOCheckBrand.objects.for_team(self.team.pk).filter(brand_id=newco).exists()
        assert has_stale_brands(self.team.pk)

    def test_a_pass_before_the_first_stats_pass_leaves_no_past_run_without_stats(self) -> None:
        # The oldest run is the one the brand pass names, and the newer one has nothing for it to match.
        self._check(at=dt.datetime(2026, 11, 1, 15, tzinfo=dt.UTC), text="newco beats rival")
        untouched = str(uuid.uuid4())
        self._check(at=dt.datetime(2026, 11, 8, 15, tzinfo=dt.UTC), text="nothing to see", run_id=untouched)

        create_brand(self.team, "newco")
        enrich_check_brands(self.team.pk)
        write_pending_run_stats(self.team.pk)

        assert AEORunStat.objects.for_team(self.team.pk).filter(run_id=untouched).exists()

    def test_a_run_stopped_before_its_last_step_is_closed_and_gets_its_stats(self) -> None:
        register_run(self.team.pk, self.run_id)
        self._check(at=dt.datetime(2026, 11, 10, 15, tzinfo=dt.UTC))

        request_open_run_stats(self.team.pk, run_live=True)
        assert AEORun.objects.for_team(self.team.pk).get(run_id=self.run_id).ended_at is None

        request_open_run_stats(self.team.pk, run_live=False)
        write_pending_run_stats(self.team.pk)

        assert AEORun.objects.for_team(self.team.pk).get(run_id=self.run_id).ended_at is not None
        assert AEORunStat.objects.for_team(self.team.pk).get(brand_id__isnull=True).checks == 1

    def test_a_stats_pass_keeps_the_stored_results_until_its_last_run_is_written(self) -> None:
        for _ in range(3):
            self._check(at=dt.datetime(2026, 11, 10, 15, tzinfo=dt.UTC), run_id=str(uuid.uuid4()))
        computes: list[int] = []
        write = run_stats.write_run_stats

        def compute() -> int:
            computes.append(1)
            return len(computes)

        def write_then_read(team_id: int, run_id: str, **kwargs: Any) -> bool:
            # Each run commits on its own, so what it queues for its commit runs before the next read.
            with self.captureOnCommitCallbacks(execute=True):
                written = write(team_id, run_id, **kwargs)
            stored_result(self.team.pk, "probe", (), compute)
            return written

        with patch.object(run_stats, "write_run_stats", write_then_read):
            assert write_pending_run_stats(self.team.pk) == 3

        # The reads during the pass count the fact rows, which stay right until the last run is written.
        assert len(computes) == 1
        stored_result(self.team.pk, "probe", (), compute)
        assert len(computes) == 2

    def test_runs_from_before_the_queue_get_their_stats_and_get_them_again_in_a_new_timezone(self) -> None:
        self._check(at=dt.datetime(2026, 11, 10, 3, tzinfo=dt.UTC))
        assert has_pending_run_stats(self.team.pk)

        write_pending_run_stats(self.team.pk)
        assert AEORunStat.objects.for_team(self.team.pk).get(brand_id__isnull=True).day == dt.date(2026, 11, 9)

        self.team.timezone = "UTC"
        self.team.save()
        assert has_pending_run_stats(self.team.pk)
        write_pending_run_stats(self.team.pk)
        assert AEORunStat.objects.for_team(self.team.pk).get(brand_id__isnull=True).day == dt.date(2026, 11, 10)


class TestRunStatReads(RunStatsTestCase):
    def _fixtures(self) -> None:
        with team_scope(self.team.pk):
            AEOBrand.objects.filter(id=self.rival).update(
                domain="rival.com", kind=BrandKind.COMPETITOR, status=BrandStatus.CONFIRMED
            )
            # The brand rows match an alias, which `names_brand` does not read.
            AEOBrand.objects.filter(domain="acme.com").update(aliases=["hogly"])
        branded = self._prompt("does acme track events", "Pricing")
        generic = self._prompt("best analytics tool", "Setup")
        tz = ZoneInfo(self.team.timezone)
        today = dt.datetime.now(tz).date()

        def at(days_ago: int, hour: int = 12, minute: int = 0) -> dt.datetime:
            return dt.datetime.combine(today - dt.timedelta(days=days_ago), dt.time(hour, minute), tzinfo=tz)

        current_run, previous_run = str(uuid.uuid4()), str(uuid.uuid4())
        cited = ["https://acme.com/pricing", "https://rival.com/compare"]
        for days_ago in (1, 2, 3):
            for engine in ("e1", "e2"):
                self._check(
                    at=at(days_ago),
                    engine=engine,
                    prompt=generic,
                    topic="Setup" if days_ago != 2 else "setup",
                    cited=engine == "e1",
                    position=1 if engine == "e1" else None,
                    cited_urls=cited if engine == "e1" else ["https://rival.com/compare"],
                    run_id=current_run,
                )
            self._check(at=at(days_ago), engine="e1", prompt=branded, text="hogly and rival", run_id=current_run)
        self._check(at=at(1, 23, 30), engine="e1", prompt=generic, topic="Setup", failed=True, run_id=current_run)
        archived = self._prompt("an archived question", "Setup")
        self._check(at=at(2), engine="e2", prompt=archived, topic="Setup", cited=True, position=2, run_id=current_run)
        with team_scope(self.team.pk):
            AEOPrompt.objects.filter(id=archived.id).update(archived_at=dt.datetime.now(dt.UTC))
        self._check(at=at(2), engine="e1", prompt=generic, mode=CheckMode.NO_SEARCH, run_id=current_run)
        for days_ago in (10, 11, 12):
            self._check(
                at=at(days_ago), engine="e1", prompt=generic, topic="Setup", text="rival wins", run_id=previous_run
            )
            self._check(
                at=at(days_ago),
                engine="e1",
                prompt=branded,
                cited=True,
                position=3,
                cited_urls=cited,
                run_id=previous_run,
            )

    def _reads(
        self,
        segment: BrandedSegment = BrandedSegment.ALL,
        engine: str | None = None,
        topic: str | None = None,
        current_prompts: bool = False,
        tz: str | None = None,
    ) -> tuple:
        tz = tz or self.team.timezone
        return (
            get_prompt_set_overview(
                self.team.pk,
                timezone_name=tz,
                date_from="-7d",
                branded=segment,
                engine=engine,
                topic=topic,
                current_prompts=current_prompts,
                refresh=True,
            ),
            get_prompt_set_rankings(
                self.team.pk,
                timezone_name=tz,
                date_from="-7d",
                branded=segment,
                engine=engine,
                topic=topic,
                current_prompts=current_prompts,
                refresh=True,
            ),
            get_prompt_set_movers(
                self.team.pk,
                timezone_name=tz,
                date_from="-7d",
                branded=segment,
                engine=engine,
                topic=topic,
                refresh=True,
            ),
        )

    @parameterized.expand(
        [
            ("all", BrandedSegment.ALL, None, None, False),
            ("branded", BrandedSegment.BRANDED, None, None, False),
            ("non_branded", BrandedSegment.NON_BRANDED, None, None, False),
            ("engine", BrandedSegment.ALL, "e2", None, False),
            ("topic", BrandedSegment.ALL, None, "setup", False),
            ("current_prompts", BrandedSegment.ALL, None, None, True),
        ]
    )
    def test_reads_from_the_run_stats_equal_reads_from_the_checks(
        self, _name: str, segment: BrandedSegment, engine: str | None, topic: str | None, current_prompts: bool
    ) -> None:
        self._fixtures()

        from_checks = self._reads(segment, engine, topic, current_prompts)
        assert not run_stats.ready(self.team.pk, timezone_name=self.team.timezone)
        write_pending_run_stats(self.team.pk)
        assert run_stats.ready(self.team.pk, timezone_name=self.team.timezone)

        assert self._reads(segment, engine, topic, current_prompts) == from_checks
        assert from_checks[0].current.checks > 0

    @parameterized.expand(
        [
            ("live_run",),
            ("timezone_change",),
            ("own_domain_change",),
            ("own_brand_edit",),
            ("topic_rename",),
            ("read_in_another_timezone",),
        ]
    )
    def test_reads_while_a_run_is_open_or_stats_wait_for_a_rewrite_equal_reads_from_the_checks(
        self, change: str
    ) -> None:
        self._fixtures()
        write_pending_run_stats(self.team.pk)
        assert run_stats.ready(self.team.pk, timezone_name=self.team.timezone)

        if change == "live_run":
            live = str(uuid.uuid4())
            register_run(self.team.pk, live)
            for _ in range(3):
                self._check(at=dt.datetime.now(dt.UTC), engine="e1", cited_urls=["https://rival.com/x"], run_id=live)
        elif change == "timezone_change":
            self.team.timezone = "Asia/Tokyo"
            self.team.save()
        elif change == "own_domain_change":
            with team_scope(self.team.pk):
                AEOBrand.objects.filter(domain="rival.com").update(kind=BrandKind.OWN)
            recompute_own_citations(self.team.pk)
        elif change == "own_brand_edit":
            # The recompute this edit queues runs later, so the reads come before it.
            update_brand(self.team.pk, str(self.rival), BrandUpdate(kind=BrandKind.OWN))
        elif change == "topic_rename":
            rename_topic(self.team.pk, "Setup", "Onboarding")
        tz = "Asia/Tokyo" if change == "read_in_another_timezone" else None

        with patch.object(run_stats, "ready", return_value=False):
            from_checks = self._reads(tz=tz)
        assert self._reads(tz=tz) == from_checks

    @parameterized.expand(
        [("own_brand_saved_unchanged", "acme.com", True), ("competitor_made_own", "rival.com", False)]
    )
    def test_a_brand_edit_marks_the_stats_pending_only_when_it_changes_the_own_brands(
        self, _name: str, domain: str, stays_ready: bool
    ) -> None:
        self._fixtures()
        write_pending_run_stats(self.team.pk)
        with team_scope(self.team.pk):
            brand_id = AEOBrand.objects.get(domain=domain).id

        with (
            patch.object(tasks.write_aeo_run_stats_task, "delay") as stats_pass,
            patch.object(tasks.recompute_aeo_own_citations_task, "apply_async"),
            patch.object(tasks.enrich_aeo_check_brands_task, "apply_async"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            update_brand(self.team.pk, str(brand_id), BrandUpdate(kind=BrandKind.OWN))

        assert run_stats.ready(self.team.pk, timezone_name=self.team.timezone) is stays_ready
        # The debounced recompute starts the pass when it finishes, so the edit starts none of its own.
        stats_pass.assert_not_called()

    def test_a_topic_python_lowercases_differently_reads_the_same_from_the_run_stats(self) -> None:
        self._fixtures()
        # Python lowercases a final sigma to "ς"; the database's lower() does not.
        greek = self._prompt("ποιο εργαλείο", "ΟΣ")
        self._check(at=dt.datetime.now(dt.UTC) - dt.timedelta(days=1), engine="e1", prompt=greek, topic="ΟΣ")
        from_checks = self._reads()

        write_pending_run_stats(self.team.pk)

        assert run_stats.ready(self.team.pk, timezone_name=self.team.timezone)
        assert self._reads() == from_checks

    def test_an_overview_read_while_a_rename_commits_between_its_topic_reads_still_answers(self) -> None:
        self._fixtures()
        renamed: list[bool] = []

        def rename_before_the_engine_topic_read(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
            engine_topic_read = (
                '"posthog_aeo_citation_check"."engine"' in sql
                and 'LOWER("posthog_aeo_citation_check"."prompt_topic")' in sql
            )
            if engine_topic_read and not renamed:
                renamed.append(True)
                rename_topic(self.team.pk, "Setup", "Onboarding")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(rename_before_the_engine_topic_read):
            overview = self._reads()[0]

        assert renamed
        assert {row.topic for row in overview.engine_topics} >= {"Onboarding"}

    @parameterized.expand([("topic_rename",), ("own_domain_change",)])
    def test_a_change_to_the_history_rewrites_the_stats_at_once(self, change: str) -> None:
        self._fixtures()
        write_pending_run_stats(self.team.pk)

        with (
            patch.object(tasks.write_aeo_run_stats_task, "delay", tasks.write_aeo_run_stats_task),
            patch.object(tasks.refresh_aeo_stored_results_for_team_task, "delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            if change == "topic_rename":
                rename_topic(self.team.pk, "Setup", "Onboarding")
            else:
                with team_scope(self.team.pk):
                    AEOBrand.objects.filter(domain="rival.com").update(kind=BrandKind.OWN)
                recompute_own_citations(self.team.pk)

        assert run_stats.ready(self.team.pk, timezone_name=self.team.timezone)
        stats = AEORunStat.objects.for_team(self.team.pk).filter(brand_id__isnull=True)
        if change == "topic_rename":
            topics = set(stats.values_list("topic", flat=True))
            assert "Onboarding" in topics and not {"Setup", "setup"} & topics
        else:
            assert sum(stats.values_list("own_mentioned", flat=True)) == sum(
                stats.values_list("checks", flat=True)
            ) - sum(stats.values_list("failed", flat=True))
