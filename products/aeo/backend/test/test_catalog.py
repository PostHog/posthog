import uuid
import datetime as dt
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core.cache import caches
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized

from posthog.models.team import Team

from products.aeo.backend.catalog import (
    add_suggested_competitors,
    competitor_candidates,
    recompute_own_citations,
    registrable_domain,
    sync_brands_from_run,
)
from products.aeo.backend.engines import MAX_URLS_PER_CHECK, own_domains_key, top_domains
from products.aeo.backend.facade.api import list_domains_across_teams
from products.aeo.backend.facade.contracts import (
    BrandKind,
    BrandSource,
    BrandStatus,
    CompetitorCandidate,
    SuggestedCompetitor,
)
from products.aeo.backend.models import AEOBrand, AEOCitationCheck, AEOPrompt
from products.aeo.backend.suggestions import SUGGESTION_CACHE_ALIAS
from products.aeo.backend.test.factories import (
    create_brand,
    create_citation_check,
    create_own_brand,
    store_what_the_runner_stores,
)
from products.aeo.backend.test.test_shadow import fake_jev
from products.ml_inference.backend.facade.contracts import DEFAULT_DECISION_MODEL, DecisionGatewayError


class TestSyncBrandsFromRun(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.prompt = AEOPrompt.objects.for_team(self.team.id).create(
            team=self.team, prompt="best analytics?", prompt_hash="h", prompt_source=AEOPrompt.Source.MANUAL
        )

    def _check(
        self, run_id: str, cited_urls: list[str], *, failed: bool = False, team: Team | None = None, **fields: Any
    ) -> AEOCitationCheck:
        team = team or self.team
        prompt = self.prompt if team == self.team else self._prompt_for(team)
        return AEOCitationCheck.objects.for_team(team.id).create(
            team=team,
            prompt=prompt,
            run_id=run_id,
            prompt_text=self.prompt.prompt,
            prompt_source=self.prompt.prompt_source,
            prompt_hash=self.prompt.prompt_hash,
            engine="claude-web-search",
            model="claude",
            check_failed=failed,
            cited_urls=cited_urls,
            **fields,
        )

    def _prompt_for(self, team: Team) -> AEOPrompt:
        return AEOPrompt.objects.for_team(team.id).create(
            team=team, prompt=self.prompt.prompt, prompt_hash="h", prompt_source=AEOPrompt.Source.MANUAL
        )

    def _catalog(self) -> dict[str, dict[str, Any]]:
        return {
            brand.domain: {"name": brand.name, "kind": brand.kind, "status": brand.status}
            for brand in AEOBrand.objects.for_team(self.team.id)
        }

    def test_adds_each_domain_the_run_cited(self) -> None:
        run_id, other_run_id = str(uuid.uuid4()), str(uuid.uuid4())
        self._check(run_id, ["https://docs.amplitude.com/a", "https://amplitude.com/b", "https://www.reddit.com/r/x"])
        self._check(run_id, ["https://docs.example.com/guide", "https://news.ycombinator.com/item"])
        self._check(run_id, ["https://heap.io/failed"], failed=True)
        self._check(other_run_id, ["https://mixpanel.com/other-run"])

        result = sync_brands_from_run(self.team.id, run_id)

        assert (result.domains, result.created) == (4, 4)
        assert self._catalog() == {
            "amplitude.com": {"name": "Amplitude", "kind": BrandKind.UNKNOWN, "status": BrandStatus.SUGGESTED},
            "reddit.com": {"name": "Reddit", "kind": BrandKind.PUBLISHER, "status": BrandStatus.CONFIRMED},
            "example.com": {"name": "Example", "kind": BrandKind.UNKNOWN, "status": BrandStatus.SUGGESTED},
            "news.ycombinator.com": {
                "name": "Ycombinator",
                "kind": BrandKind.PUBLISHER,
                "status": BrandStatus.CONFIRMED,
            },
        }

    def test_later_run_adds_only_new_domains_and_keeps_peoples_edits(self) -> None:
        first_run, second_run = str(uuid.uuid4()), str(uuid.uuid4())
        self._check(first_run, ["https://amplitude.com/a"])
        sync_brands_from_run(self.team.id, first_run)
        AEOBrand.objects.for_team(self.team.id).filter(domain="amplitude.com").update(
            name="Amplitude Analytics", kind=BrandKind.COMPETITOR, status=BrandStatus.CONFIRMED
        )
        self._check(second_run, ["https://amplitude.com/b", "https://statsig.com/a"])

        result = sync_brands_from_run(self.team.id, second_run)

        assert result.created == 1
        assert self._catalog() == {
            "amplitude.com": {
                "name": "Amplitude Analytics",
                "kind": BrandKind.COMPETITOR,
                "status": BrandStatus.CONFIRMED,
            },
            "statsig.com": {"name": "Statsig", "kind": BrandKind.UNKNOWN, "status": BrandStatus.SUGGESTED},
        }

    def test_run_synced_through_a_child_environment_lands_on_the_parent_catalog(self) -> None:
        child = Team.objects.create(organization=self.organization, parent_team=self.team, name="Staging")
        run_id = str(uuid.uuid4())
        self._check(run_id, ["https://amplitude.com/a"])

        sync_brands_from_run(child.id, run_id)

        assert list(AEOBrand.objects.for_team(child.id).values_list("domain", "team_id")) == [
            ("amplitude.com", self.team.id)
        ]

    @parameterized.expand(
        [
            ("own_domain_added", BrandKind.OWN, BrandStatus.CONFIRMED, False, True),
            ("relabeled_as_competitor", BrandKind.COMPETITOR, BrandStatus.CONFIRMED, True, False),
            ("own_brand_ignored", BrandKind.OWN, BrandStatus.IGNORED, True, False),
            ("already_current", BrandKind.OWN, BrandStatus.CONFIRMED, True, True),
        ]
    )
    def test_recompute_own_citations_follows_the_current_own_domains(
        self, _name: str, kind: BrandKind, status: BrandStatus, stored_cited: bool, expect_cited: bool
    ) -> None:
        AEOBrand.objects.for_team(self.team.id).create(
            team=self.team, name="Example", domain="example.com", kind=kind, status=status, source=BrandSource.MANUAL
        )
        cited_urls = ["https://rival.example.org/a", "https://docs.example.com/b", "https://example.com/c"]
        cited: dict[str, Any] = {"cited": True, "target_urls": cited_urls[1:], "target_best_position": 2}
        not_cited: dict[str, Any] = {"cited": False, "target_urls": [], "target_best_position": None}
        sentiment: dict[str, Any] = {
            "brand_sentiment": "positive",
            "brand_sentiment_score": 0.9,
            "brand_sentiment_sentences": [{"start": 0, "end": 7, "label": "positive", "score": 0.9}],
        }
        cleared: dict[str, Any] = dict.fromkeys(sentiment)
        run_id = str(uuid.uuid4())
        mine = self._check(run_id, cited_urls, **(cited if stored_cited else not_cited), **sentiment)
        failed = self._check(run_id, cited_urls, failed=True, **not_cited)
        other_team = Team.objects.create(organization=self.organization, name="Other")
        stale: dict[str, Any] = {
            "cited": True,
            "target_urls": ["https://stale.example.net/"],
            "target_best_position": 9,
        }
        other = self._check(run_id, cited_urls, team=other_team, **stale, **sentiment)

        changed = recompute_own_citations(self.team.id)

        fields = ("cited", "target_urls", "target_best_position", *sentiment)
        expected = (cited if expect_cited else not_cited) | (sentiment if stored_cited == expect_cited else cleared)
        assert changed == (0 if stored_cited == expect_cited else 1)
        assert AEOCitationCheck.objects.for_team(self.team.id).filter(id=mine.id).values(*fields).get() == expected
        assert AEOCitationCheck.objects.for_team(self.team.id).filter(id=failed.id).values(*fields).get() == {
            **not_cited,
            **cleared,
        }
        assert AEOCitationCheck.objects.for_team(other_team.id).filter(id=other.id).values(*fields).get() == {
            **stale,
            **sentiment,
        }

    def test_recompute_keeps_a_match_cited_past_the_stored_citations(self) -> None:
        AEOBrand.objects.for_team(self.team.id).create(
            team=self.team,
            name="Example",
            domain="example.com",
            kind=BrandKind.OWN,
            status=BrandStatus.CONFIRMED,
            source=BrandSource.MANUAL,
        )
        stored = [f"https://rival{index}.example.org/" for index in range(MAX_URLS_PER_CHECK)]
        check = self._check(
            str(uuid.uuid4()),
            stored,
            cited=True,
            target_urls=["https://example.com/deep"],
            target_best_position=MAX_URLS_PER_CHECK + 1,
        )

        changed = recompute_own_citations(self.team.id)

        assert changed == 0
        assert AEOCitationCheck.objects.for_team(self.team.id).filter(id=check.id).values(
            "cited", "target_urls", "target_best_position"
        ).get() == {"cited": True, "target_urls": ["https://example.com/deep"], "target_best_position": 41}

    @parameterized.expand(
        [
            ("keyed_for_other_own_domains", ["posthog.com"], False, True, True),
            ("recorded_before_the_key", None, None, False, True),
            ("keyed_for_the_current_own_domains_before_the_brand_flag", ["example.com"], None, False, True),
            ("keyed_for_the_current_own_domains", ["example.com"], False, False, False),
        ]
    )
    def test_recompute_clears_sentiment_scored_for_other_own_domains_even_when_citations_match(
        self,
        _name: str,
        stored_domains: list[str] | None,
        stored_names_brand: bool | None,
        expect_cleared: bool,
        expect_names_brand: bool,
    ) -> None:
        AEOBrand.objects.for_team(self.team.id).create(
            team=self.team,
            name="Example",
            domain="example.com",
            kind=BrandKind.OWN,
            status=BrandStatus.CONFIRMED,
            source=BrandSource.MANUAL,
        )
        sentiment: dict[str, Any] = {
            "brand_sentiment": "positive",
            "brand_sentiment_score": 0.9,
            "brand_sentiment_sentences": [{"start": 0, "end": 7, "label": "positive", "score": 0.9}],
        }
        cleared: dict[str, Any] = dict.fromkeys(sentiment)
        check = self._check(
            str(uuid.uuid4()),
            ["https://rival.example.org/a"],
            cited=False,
            target_urls=[],
            target_best_position=None,
            own_domains_key=own_domains_key(stored_domains) if stored_domains is not None else None,
            answer_text="Example is fine.",
            names_brand=stored_names_brand,
            **sentiment,
        )

        changed = recompute_own_citations(self.team.id)

        assert changed == 0
        # A cleared check must read as SQL NULL, which is what the sentiment scorer filters on.
        assert (
            AEOCitationCheck.objects.for_team(self.team.id)
            .filter(id=check.id, brand_sentiment_sentences__isnull=True)
            .exists()
            is expect_cleared
        )
        assert AEOCitationCheck.objects.for_team(self.team.id).filter(id=check.id).values(
            *sentiment, "own_domains_key", "names_brand"
        ).get() == {
            **(cleared if expect_cleared else sentiment),
            "own_domains_key": own_domains_key(["example.com"]),
            "names_brand": expect_names_brand,
        }

    @parameterized.expand([("answered_checks", False), ("failed_checks", True)])
    def test_recompute_sets_whether_each_prompt_names_an_own_brand(self, _name: str, failed: bool) -> None:
        AEOBrand.objects.for_team(self.team.id).create(
            team=self.team,
            name="Example",
            domain="example.com",
            kind=BrandKind.OWN,
            status=BrandStatus.CONFIRMED,
            source=BrandSource.MANUAL,
        )
        checks = AEOCitationCheck.objects.for_team(self.team.id)
        unfilled = self._check(str(uuid.uuid4()), [], failed=failed)
        stale = self._check(
            str(uuid.uuid4()), [], failed=failed, prompt_branded=True, own_domains_key=own_domains_key(["other.com"])
        )
        checks.filter(id=unfilled.id).update(prompt_text="Is Example good for funnels?")
        checks.filter(id=stale.id).update(prompt_text="Best funnel tool?")

        recompute_own_citations(self.team.id)

        assert dict(checks.filter(id__in=[unfilled.id, stale.id]).values_list("id", "prompt_branded")) == {
            unfilled.id: True,
            stale.id: False,
        }

    def test_recompute_reads_only_unfilled_prompts_while_the_own_domains_stay_the_same(self) -> None:
        AEOBrand.objects.for_team(self.team.id).create(
            team=self.team,
            name="Example",
            domain="example.com",
            kind=BrandKind.OWN,
            status=BrandStatus.CONFIRMED,
            source=BrandSource.MANUAL,
        )
        self._check(
            str(uuid.uuid4()),
            [],
            prompt_branded=False,
            names_brand=False,
            own_domains_key=own_domains_key(["example.com"]),
        )

        with CaptureQueriesContext(connection) as queries:
            recompute_own_citations(self.team.id)

        branded_writes = [q["sql"] for q in queries.captured_queries if 'SET "prompt_branded"' in q["sql"]]
        assert branded_writes and all('"prompt_branded" IS NULL' in sql for sql in branded_writes)

    @parameterized.expand(
        [
            ("subdomain", "https://blog.example.co.uk/post", "example.co.uk"),
            ("uppercase_host", "https://WWW.Example.com/", "example.com"),
            ("no_host", "not a url", None),
            ("bare_suffix", "https://co.uk/", None),
            ("longer_than_the_column", f"https://{'a' * 250}.com/", None),
        ]
    )
    def test_registrable_domain(self, _name: str, url: str, expected: str | None) -> None:
        assert registrable_domain(url) == expected


BOTH = ["lantern.example.org", "beacon.example.org"]


class TestCompetitorCandidates(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.prompt = AEOPrompt.objects.for_team(self.team.id).create(
            team=self.team, prompt="which lighting tools?", prompt_hash="h", prompt_source=AEOPrompt.Source.MANUAL
        )
        create_own_brand(self.team, "example.com")

    def _brand(self, name: str, domain: str, *, status: BrandStatus = BrandStatus.SUGGESTED) -> AEOBrand:
        return AEOBrand.objects.for_team(self.team.id).create(
            team=self.team, name=name, domain=domain, status=status, source=BrandSource.CITATIONS
        )

    def test_research_promotes_a_cataloged_unknown_brand_and_keeps_peoples_decisions(self) -> None:
        unknown = self._brand("Lumen", "lumen.example")
        ignored = self._brand("Glow", "glow.example", status=BrandStatus.IGNORED)
        confirmed = self._brand("Shade", "shade.example", status=BrandStatus.CONFIRMED)

        added = add_suggested_competitors(
            self.team.id,
            tuple(
                SuggestedCompetitor(name=name, domain=domain)
                for name, domain in [
                    ("Lumen", "lumen.example"),
                    ("Glow", "glow.example"),
                    ("Shade", "shade.example"),
                    ("Beam", "beam.example"),
                ]
            ),
        )

        assert added == 2
        brands = {b.domain: (b.kind, b.status) for b in AEOBrand.objects.for_team(self.team.id).exclude(kind="own")}
        assert brands == {
            unknown.domain: (BrandKind.COMPETITOR, BrandStatus.SUGGESTED),
            ignored.domain: (BrandKind.UNKNOWN, BrandStatus.IGNORED),
            confirmed.domain: (BrandKind.UNKNOWN, BrandStatus.CONFIRMED),
            "beam.example": (BrandKind.COMPETITOR, BrandStatus.SUGGESTED),
        }

    def _answer(
        self, text: str, hosts: list[str], *, prompt_text: str = "which lighting tools?", days_ago: int = 0
    ) -> None:
        cited_urls = [f"https://{host}/page" for host in hosts]
        check = AEOCitationCheck.objects.for_team(self.team.id).create(
            team=self.team,
            prompt=self.prompt,
            run_id=uuid.uuid4(),
            prompt_text=prompt_text,
            prompt_source=self.prompt.prompt_source,
            prompt_hash=self.prompt.prompt_hash,
            engine="claude-web-search",
            model="claude",
            answer_text=text,
            cited_urls=cited_urls,
            top_cited_domains=top_domains(cited_urls),
        )
        AEOCitationCheck.objects.for_team(self.team.id).filter(id=check.id).update(
            created_at=timezone.now() - dt.timedelta(days=days_ago)
        )
        store_what_the_runner_stores(check.id)

    def test_ranks_suggested_brands_that_non_branded_answers_both_name_and_cite(self) -> None:
        lantern = self._brand("Lantern", "lantern.example.org")
        beacon = self._brand("Beacon", "beacon.example.org")
        self._brand("Harbor", "harbor.example.org")
        self._brand("Summit", "summit.example.org")
        self._brand("Rival", "rival.example.org", status=BrandStatus.CONFIRMED)
        self._brand("Quiet", "quiet.example.org", status=BrandStatus.IGNORED)
        self._brand("Example", "example.de")
        self._answer(
            "Lantern, Beacon, Summit, Rival, Quiet and Example all work. Harborview too.",
            [
                "lantern.example.org",
                "beacon.example.org",
                "harbor.example.org",
                "rival.example.org",
                "quiet.example.org",
                "example.de",
            ],
        )
        # Two hosts of the same brand in one answer stay one citing answer.
        self._answer(
            "Lantern is popular in harbors.",
            ["lantern.example.org", "docs.lantern.example.org", "beacon.example.org"],
        )
        self._answer("Try lantern.", ["beacon.example.org"])
        self._answer(
            "Lantern and Beacon.",
            ["lantern.example.org", "beacon.example.org"],
            prompt_text="is example better than lantern?",
        )
        self._answer("Beacon.", ["beacon.example.org"], days_ago=8)

        candidates = competitor_candidates(self.team.id, limit=20)

        assert candidates == [
            CompetitorCandidate(
                brand_id=str(lantern.id),
                name="Lantern",
                domain="lantern.example.org",
                answers_naming=3,
                answers_citing=2,
            ),
            CompetitorCandidate(
                brand_id=str(beacon.id),
                name="Beacon",
                domain="beacon.example.org",
                answers_naming=1,
                answers_citing=3,
            ),
        ]
        assert [candidate.domain for candidate in competitor_candidates(self.team.id, limit=1)] == [
            "lantern.example.org"
        ]
        AEOBrand.objects.for_team(self.team.id).filter(id=beacon.id).update(kind=BrandKind.COMPETITOR)
        assert [candidate.domain for candidate in competitor_candidates(self.team.id, limit=20)] == [
            "beacon.example.org",
            "lantern.example.org",
        ]

    def test_only_answers_to_the_current_prompts_suggest_competitors(self) -> None:
        self._brand("Lantern", "lantern.example.org")
        self._answer("Lantern is the one.", ["lantern.example.org"])
        AEOPrompt.objects.for_team(self.team.id).filter(id=self.prompt.id).update(
            archived_at=timezone.now(), active=False
        )
        self.prompt = AEOPrompt.objects.for_team(self.team.id).create(
            team=self.team, prompt="which beacon tools?", prompt_hash="b", prompt_source=AEOPrompt.Source.MANUAL
        )
        beacon = self._brand("Beacon", "beacon.example.org")
        quiet = self._brand("Quiet", "quiet.example.org")
        AEOBrand.objects.for_team(self.team.id).filter(id__in=[beacon.id, quiet.id]).update(kind=BrandKind.COMPETITOR)
        self._answer("Beacon is great.", [], prompt_text="which beacon tools?")

        assert [candidate.domain for candidate in competitor_candidates(self.team.id, limit=20)] == [
            "beacon.example.org"
        ]

    @parameterized.expand(
        [
            # The second read reuses the live verdicts, or, after a failed ask, waits out the cooldown, so the model
            # is asked once.
            (
                "live_jev_drops_the_brands_it_rejects",
                "live",
                True,
                None,
                ["beacon.example.org"],
                DEFAULT_DECISION_MODEL,
                1,
            ),
            (
                "live_falls_back_without_an_answer",
                "live",
                True,
                DecisionGatewayError(429, "busy"),
                BOTH,
                "heuristic",
                1,
            ),
            ("shadow_keeps_every_brand", "shadow", True, None, BOTH, "heuristic", 0),
            ("no_ai_approval_turns_it_off", "live", False, None, BOTH, None, 0),
        ]
    )
    def test_decision_model_flag(
        self,
        _name: str,
        variant: str,
        approved: bool,
        failure: Exception | None,
        shown: list[str],
        live_model: str | None,
        jev_requests: int,
    ) -> None:
        caches[SUGGESTION_CACHE_ALIAS].clear()
        self.organization.is_ai_data_processing_approved = approved
        self.organization.save()
        self._brand("Lantern", "lantern.example.org")
        self._brand("Beacon", "beacon.example.org")
        self._answer("Lantern and Beacon.", ["lantern.example.org", "beacon.example.org"])
        self._answer("Lantern again.", ["lantern.example.org"])
        jev = fake_jev(lambda text: 0.1 if text.startswith("Lantern") else 0.9)

        with (
            patch("posthog.ph_client.posthoganalytics.get_feature_flag", return_value=variant),
            patch(
                "products.ml_inference.backend.facade.api.decide_when_available", side_effect=failure or jev
            ) as decide,
            patch("products.aeo.backend.tasks.tasks.shadow_aeo_competitors_task.delay") as delay,
        ):
            assert [c.domain for c in competitor_candidates(self.team.id, limit=20)] == shown
            competitor_candidates(self.team.id, limit=20)

        assert decide.call_count == jev_requests
        # A second read inside the debounce window queues no shadow run.
        assert [call.args[1]["live_model"] for call in delay.call_args_list] == ([live_model] if live_model else [])
        if live_model:
            payload = delay.call_args.args[1]
            assert payload["site"]["site"] == "example.com"
            assert [b["domain"] for b in payload["brands"]] == list(BOTH)
            assert payload["live"] == {domain: domain in shown for domain in BOTH}

    @parameterized.expand(
        [
            # Verdicts were about the old site, so the new one is asked again.
            ("a_new_own_brand_asks_again", "renamed", 2),
            # Another read is asking, so this one shows the heuristic list rather than ask too.
            ("a_read_already_asking_holds_the_others_off", "asking", 0),
        ]
    )
    def test_live_decision_reuse(self, _name: str, change: str, jev_requests: int) -> None:
        cache = caches[SUGGESTION_CACHE_ALIAS]
        cache.clear()
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        self._brand("Lantern", "lantern.example.org")
        self._answer("Lantern.", ["lantern.example.org"])
        with (
            patch("posthog.ph_client.posthoganalytics.get_feature_flag", return_value="live"),
            patch(
                "products.ml_inference.backend.facade.api.decide_when_available", side_effect=fake_jev(lambda _: 0.9)
            ) as decide,
            patch("products.aeo.backend.tasks.tasks.shadow_aeo_competitors_task.delay"),
        ):
            if change == "renamed":
                competitor_candidates(self.team.id, limit=20)
                AEOBrand.objects.for_team(self.team.id).filter(kind="own").update(name="Renamed")
            else:
                cache.add(f"aeo_jev_live_asking:{self.team.id}", 1)
            assert [c.domain for c in competitor_candidates(self.team.id, limit=20)] == ["lantern.example.org"]

        assert decide.call_count == jev_requests


class TestListDomainsAcrossTeams(BaseTest):
    def test_lists_brand_domains_and_recently_cited_hosts_from_every_team_most_cited_first(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other aeo team")
        create_own_brand(self.team, "example.com")
        create_brand(other_team, "rival")
        cited = {
            create_citation_check(self.team, "recent"): (["docs.example.com", "www.g2.com"], 1),
            create_citation_check(other_team, "other"): (["news.example.net", "www.g2.com", ""], 2),
            create_citation_check(self.team, "old"): (["old.example.org"], 31),
        }
        for check_id, (hosts, days_ago) in cited.items():
            AEOCitationCheck.objects.unscoped().filter(id=check_id).update(
                top_cited_domains=hosts, created_at=timezone.now() - dt.timedelta(days=days_ago)
            )

        domains = list_domains_across_teams(cited_since=timezone.now() - dt.timedelta(days=30))

        assert domains == ["www.g2.com", "docs.example.com", "news.example.net", "example.com", "rival.example.com"]
