import uuid
import datetime as dt

from posthog.test.base import BaseTest

from parameterized import parameterized

from posthog.models.scoping import team_scope

from products.aeo.backend.catalog import recompute_own_citations
from products.aeo.backend.check_brands import enrich_check_brands
from products.aeo.backend.facade.contracts import CheckMode
from products.aeo.backend.models import AEOBrand, AEOCitationCheck, AEOPrompt, AEORunStat
from products.aeo.backend.run_stats import has_pending_run_stats, rollup_run, write_pending_run_stats
from products.aeo.backend.test.factories import create_brand, create_own_brand, store_what_the_runner_stores

STAT_FIELDS = (
    "day",
    "engine",
    "topic",
    "brand_id",
    "checks",
    "failed",
    "cited",
    "mentioned",
    "own_mentioned",
    "position_sum",
    "position_count",
)


class TestRunStats(BaseTest):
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
    ) -> uuid.UUID:
        label = uuid.uuid4().hex
        with team_scope(self.team.pk):
            prompt = AEOPrompt.objects.create(
                team=self.team, prompt=f"q {label}", prompt_hash=label, prompt_source=AEOPrompt.Source.MANUAL
            )
            check = AEOCitationCheck.objects.create(
                team=self.team,
                prompt=prompt,
                run_id=self.run_id,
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

    def _stats(self) -> set[tuple]:
        return set(AEORunStat.objects.for_team(self.team.pk).values_list(*STAT_FIELDS))

    def test_a_runs_stats_count_its_web_search_checks_and_brand_rows_and_a_second_write_changes_nothing(self) -> None:
        late_evening = dt.datetime(2026, 11, 10, 3, tzinfo=dt.UTC)
        afternoon = dt.datetime(2026, 11, 10, 15, tzinfo=dt.UTC)
        self._check(at=late_evening, cited=True, position=2)
        self._check(at=afternoon, topic="pricing")
        self._check(at=afternoon, failed=True)
        self._check(at=afternoon, mode=CheckMode.NO_SEARCH)
        own_brand = AEOBrand.objects.for_team(self.team.pk).get(domain="acme.com").id

        with self.captureOnCommitCallbacks(execute=True):
            rollup_run(self.team.pk, self.run_id)
            rollup_run(self.team.pk, self.run_id)

        nov_9, nov_10 = dt.date(2026, 11, 9), dt.date(2026, 11, 10)
        assert self._stats() == {
            (nov_9, "exa-answer", "Pricing", None, 1, 0, 1, 1, 1, 2, 1),
            (nov_10, "exa-answer", "pricing", None, 1, 0, 0, 1, 1, 0, 0),
            (nov_10, "exa-answer", "Pricing", None, 1, 1, 0, 0, 0, 0, 0),
            (nov_9, "exa-answer", "Pricing", own_brand, 0, 0, 0, 1, 0, 0, 0),
            (nov_9, "exa-answer", "Pricing", self.rival, 0, 0, 0, 1, 0, 0, 0),
            (nov_10, "exa-answer", "pricing", own_brand, 0, 0, 0, 1, 0, 0, 0),
            (nov_10, "exa-answer", "pricing", self.rival, 0, 0, 0, 1, 0, 0, 0),
        }
        assert not has_pending_run_stats(self.team.pk)

    @parameterized.expand([("brand_pass",), ("reconcile",)])
    def test_a_pass_that_changes_a_runs_checks_asks_for_its_stats_again(self, change: str) -> None:
        self._check(
            at=dt.datetime(2026, 11, 10, 15, tzinfo=dt.UTC),
            text="newco beats rival",
            cited_urls=["https://newco.example/pricing"],
        )
        with self.captureOnCommitCallbacks(execute=True):
            rollup_run(self.team.pk, self.run_id)

        with self.captureOnCommitCallbacks(execute=True):
            if change == "brand_pass":
                newco = create_brand(self.team, "newco")
                enrich_check_brands(self.team.pk)
            else:
                create_own_brand(self.team, "newco.example")
                recompute_own_citations(self.team.pk)
        assert has_pending_run_stats(self.team.pk)
        write_pending_run_stats(self.team.pk)

        stats = AEORunStat.objects.for_team(self.team.pk)
        if change == "brand_pass":
            assert stats.filter(brand_id=newco, mentioned=1).exists()
        else:
            assert stats.get(brand_id__isnull=True).cited == 1
        assert not has_pending_run_stats(self.team.pk)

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
