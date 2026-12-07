import re
import json
import uuid
import random
import hashlib
from concurrent.futures import Future, ThreadPoolExecutor
from io import StringIO
from queue import Queue
from time import monotonic
from typing import Any

import pytest
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext

from celery.exceptions import SoftTimeLimitExceeded
from parameterized import parameterized

from posthog.models.team import Team

from products.aeo.backend import check_brands
from products.aeo.backend.check_brands import (
    MAX_MENTION_PLACE,
    BrandIdentity,
    BrandMatch,
    BrandMatcher,
    Mention,
    PlaceRole,
    brand_identity,
    catalog_identities,
    enrich_check_brands,
    enrich_lock,
    has_stale_brands,
    has_unresolved_checks,
    resolve_stale_brands,
    write_check_brands,
)
from products.aeo.backend.facade import api
from products.aeo.backend.facade.contracts import BrandKind, BrandSource, BrandStatus, BrandUpdate, MentionKind
from products.aeo.backend.facts import write_facts
from products.aeo.backend.models import AEOBrand, AEOCheckBrand, AEOCitationCheck, AEOPrompt

BRAND = uuid.UUID(int=1)
OTHER = uuid.UUID(int=2)


def _matcher(name: str, *, aliases: list[str] | None = None, domain: str = "brand.example") -> BrandMatcher:
    return BrandMatcher([brand_identity(BRAND, name=name, aliases=aliases or [], domain=domain)])


def _mentions(matcher: BrandMatcher, text: str) -> list[tuple[str, MentionKind, int]]:
    return [(m.surface, m.kind, m.start) for m in matcher.text_mentions(text).get(BRAND, [])]


class TestBrandMatcher(SimpleTestCase):
    def test_mention_place_stays_inside_its_column_when_more_competitors_come_first(self) -> None:
        competitors = [uuid.uuid4() for _ in range(MAX_MENTION_PLACE + 1)]
        own = uuid.uuid4()
        matcher = BrandMatcher(
            [
                BrandIdentity(
                    brand_id=brand_id, domain=f"{brand_id}.example.com", terms=(), role=role, key=str(brand_id)
                )
                for brand_id, role in [(own, PlaceRole.OWN), *((c, PlaceRole.COMPETITOR) for c in competitors)]
            ]
        )

        def named_at(brand_id: uuid.UUID, start: int) -> BrandMatch:
            mention = Mention(surface="Globex", kind=MentionKind.NAME, start=start)
            return BrandMatch(
                brand_id=brand_id, mentions=(mention,), cited=False, retrieved=False, citation_position=None
            )

        place = matcher.mention_place([named_at(own, 10), *(named_at(c, 0) for c in competitors)])

        assert place == MAX_MENTION_PLACE

    @parameterized.expand(
        [
            ("case_ignored", "Acme", "We like ACME a lot", [("ACME", MentionKind.NAME, 8)]),
            ("possessive", "Acme", "Acme's pricing", [("Acme", MentionKind.NAME, 0)]),
            ("longer_word_is_not_the_name", "Acme", "Acmeify and acmes", []),
            ("underscore_is_a_word_character", "Acme", "acme_tool", []),
            ("multi_word", "Google Analytics", "Try google analytics.", [("google analytics", MentionKind.NAME, 4)]),
            ("multi_word_needs_the_same_spacing", "Google Analytics", "google  analytics", []),
            (
                "trailing_punctuation",
                "Yahoo!",
                "Yahoo! Mail, then yahoo!",
                [("Yahoo!", MentionKind.NAME, 0), ("yahoo!", MentionKind.NAME, 18)],
            ),
            ("trailing_punctuation_then_a_word", "Yahoo!", "yahoo!mail", []),
            ("leading_punctuation", ".NET", "asp.net vs .NET", [(".NET", MentionKind.NAME, 11)]),
            ("first_whole_word_after_a_partial", "Acme", "Acmes, then Acme", [("Acme", MentionKind.NAME, 12)]),
            ("offsets_are_code_points", "Acme", "İİ Acme", [("Acme", MentionKind.NAME, 3)]),
            ("one_character_is_never_searched_for", "X", "x marks the spot", []),
            ("punctuation_only_is_never_searched_for", "!!", "wow!! !!", []),
        ]
    )
    def test_a_name_matches_as_a_whole_phrase(
        self, _name: str, name: str, text: str, expected: list[tuple[str, MentionKind, int]]
    ) -> None:
        assert _mentions(_matcher(name, domain="unrelated.example"), text) == expected

    @parameterized.expand(
        [
            ("ordinary_word", "Massive", "massive.com", "It handles massive amounts of data.", []),
            ("ordinary_words", "Plain", "plain.com", "Write it in plain text or plain English.", []),
            ("domain_label", "Context.dev", "context.dev", "Give the model more context.", []),
            ("brand_mention", "Massive", "massive.com", "Try Massive for market data.", [("Massive", 4)]),
            ("all_capitals", "Plain", "plain.com", "PLAIN vs Zendesk", [("PLAIN", 0)]),
            ("capital_inside_the_name", "mParticle", "mparticle.com", "Send it to mParticle.", [("mParticle", 11)]),
            ("brand_writes_it_lowercase", "fal", "fal.ai", "Run it on fal today.", [("fal", 10)]),
            ("alias_written_lowercase", "Fal", "fal.ai", "Run it on fal today.", [("fal", 10)], ["fal"]),
            ("domain_written_as_the_name", "fal.ai", "fal.ai", "Run it on fal today.", [("fal", 10)]),
            ("more_than_one_word", "Plain Support", "plain.com", "plain support works", [("plain support", 0)]),
            ("not_only_letters", "n8n", "n8n.io", "Self-host n8n.", [("n8n", 10)]),
        ]
    )
    def test_a_one_word_name_matches_only_where_the_text_capitalizes_it(
        self,
        _name: str,
        name: str,
        domain: str,
        text: str,
        expected: list[tuple[str, int]],
        aliases: list[str] | None = None,
    ) -> None:
        found = _mentions(_matcher(name, aliases=aliases, domain=domain), text)
        assert [(surface, start) for surface, _, start in found] == expected

    def test_writing_a_name_in_lowercase_gives_the_brand_a_new_key(self) -> None:
        capitalized = brand_identity(BRAND, name="Fal", aliases=[], domain="fal.ai")
        lowercase = brand_identity(BRAND, name="fal", aliases=[], domain="fal.ai")
        assert capitalized.key != lowercase.key

    @parameterized.expand(
        [
            ("alias", "Our pick: ACM.", [("ACM", MentionKind.ALIAS, 10)]),
            ("domain_label", "see Acmecorp docs", [("Acmecorp", MentionKind.DOMAIN_LABEL, 4)]),
            # A domain mention wins over the label inside it.
            ("bare_domain", "visit acmecorp.com today", [("acmecorp.com", MentionKind.DOMAIN, 6)]),
            ("subdomain", "docs.acmecorp.com.", [("docs.acmecorp.com", MentionKind.DOMAIN, 0)]),
            (
                "url_without_trailing_punctuation",
                "(https://www.acmecorp.com/pricing).",
                [("https://www.acmecorp.com/pricing", MentionKind.URL, 1)],
            ),
            ("email_is_not_a_domain_mention", "mail sales@Acmecorp.com", [("Acmecorp", MentionKind.DOMAIN_LABEL, 11)]),
            ("one_character_alias_is_never_searched_for", "a b c", []),
            ("citation_link_is_not_a_mention", "Fair pricing ([acmecorp.com](https://acmecorp.com/pricing)).", []),
            ("citation_link_to_a_subdomain", "Fair ([docs.acmecorp.com](https://docs.acmecorp.com/a)).", []),
            (
                "citation_link_with_parentheses_in_the_url",
                "Fair ([acmecorp.com](https://acmecorp.com/wiki/Mercury_(planet)?utm_source=openai)).",
                [],
            ),
            (
                "name_before_a_citation_link",
                "Acme Corp is fast ([www.acmecorp.com](https://www.acmecorp.com/)).",
                [("Acme Corp", MentionKind.NAME, 0)],
            ),
            (
                "link_written_in_the_prose",
                "Try [Acme Corp](https://acmecorp.com).",
                [("Acme Corp", MentionKind.NAME, 5), ("https://acmecorp.com", MentionKind.URL, 16)],
            ),
        ]
    )
    def test_a_brand_is_found_by_each_of_its_identifiers(
        self, _name: str, text: str, expected: list[tuple[str, MentionKind, int]]
    ) -> None:
        matcher = _matcher("Acme Corp", aliases=["ACM", "a", "-"], domain="acmecorp.com")
        assert _mentions(matcher, text) == expected

    @parameterized.expand(
        [
            ("registrable_domain", "acmecorp.com", [("Acmecorp", MentionKind.DOMAIN_LABEL, 0)]),
            ("www_prefix", "www.acmecorp.com", [("Acmecorp", MentionKind.DOMAIN_LABEL, 0)]),
            ("site_on_a_subdomain", "news.acmecorp.com", []),
        ]
    )
    def test_only_a_registrable_domain_names_a_brand_by_its_label(
        self, _name: str, domain: str, expected: list[tuple[str, MentionKind, int]]
    ) -> None:
        assert _mentions(_matcher("Daily Wire", domain=domain), "Acmecorp news") == expected

    def test_brands_sharing_a_first_word_are_told_apart(self) -> None:
        matcher = BrandMatcher(
            [
                brand_identity(BRAND, name="Google", aliases=[], domain="google.com"),
                brand_identity(OTHER, name="Google Analytics", aliases=[], domain="analytics.example"),
            ]
        )
        found = matcher.text_mentions("Google Analytics beats Google search")
        assert [m.start for m in found[BRAND]] == [23]
        assert [m.start for m in found[OTHER]] == [0]

    @parameterized.expand(
        [
            ("longer_name_at_the_same_start", "Google Analytics 4 or Google", {BRAND: [22], OTHER: [0]}),
            ("shorter_name_inside_a_longer_one", "Use Google Search Console", {OTHER: [4]}),
            ("names_next_to_each_other", "Google, Search Console", {BRAND: [0], OTHER: [8]}),
        ]
    )
    def test_overlapping_names_count_only_the_longest(
        self, _name: str, text: str, expected: dict[uuid.UUID, list[int]]
    ) -> None:
        matcher = BrandMatcher(
            [
                brand_identity(BRAND, name="Google", aliases=[], domain="google.com"),
                brand_identity(
                    OTHER,
                    name="Google Analytics 4",
                    aliases=["Search Console", "Google Search Console"],
                    domain="analytics.example",
                ),
            ]
        )
        found = matcher.text_mentions(text)
        assert {brand: [m.start for m in mentions] for brand, mentions in found.items()} == expected

    def test_agrees_with_the_word_regex_the_reads_used_on_random_text(self) -> None:
        names = ["acme", "acme corp", "yahoo!", ".net", "c++", "xx"]
        alphabet = ["acme", "corp", "yahoo", "!", ".", "net", "c", "+", "x", " ", "_", "-", "\n", "é"]
        rng = random.Random(7)
        for name in names:
            matcher = _matcher(name, domain="unrelated.example")
            # The word regex of the old competitor reads, with the first match's position.
            regex = re.compile(r"(^|\W)(" + re.escape(name) + r")(?=\W|$)", re.IGNORECASE)
            for _ in range(300):
                text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12)))
                first = regex.search(text)
                found = _mentions(matcher, text)
                with self.subTest(name=name, text=text):
                    assert bool(found) == bool(first)
                    if first:
                        assert found[0][2] == first.start(2)

    def test_a_name_on_every_line_keeps_only_the_first_mentions(self) -> None:
        text = "The end. " * 5000

        found = _mentions(_matcher("The"), text)

        assert [start for _, _, start in found] == [9 * i for i in range(check_brands.MAX_STORED_MENTIONS)]

    def test_keeps_the_mentions_an_unbounded_match_keeps_first(self) -> None:
        matcher = BrandMatcher(
            [
                brand_identity(BRAND, name="Acme", aliases=["acme corp", ".acme"], domain="acme.com"),
                brand_identity(OTHER, name="Corp", aliases=[], domain="corp.example"),
            ]
        )
        alphabet = ["acme", " corp", ".acme", " acme.com", " https://acme.com/acme", " www.acme.com", ", ", "\n"]
        rng = random.Random(11)
        for _ in range(300):
            text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
            bounded = matcher.text_mentions(text)
            with patch.object(check_brands, "MAX_STORED_MENTIONS", 10**9):
                unbounded = matcher.text_mentions(text)
            with self.subTest(text=text):
                assert bounded == {
                    brand_id: mentions[: check_brands.MAX_STORED_MENTIONS] for brand_id, mentions in unbounded.items()
                }


class TestResolveCheckBrands(BaseTest):
    def _brand(self, domain: str, name: str, **fields: Any) -> AEOBrand:
        return AEOBrand.objects.for_team(self.team.id).create(
            team=self.team, name=name, domain=domain, source=BrandSource.MANUAL, **fields
        )

    def _check(self, *, facts: bool = True, **fields: Any) -> AEOCitationCheck:
        prompts = AEOPrompt.objects.for_team(self.team.id)
        prompt = prompts.first() or prompts.create(
            team=self.team, prompt="best tool?", prompt_hash="h", prompt_source=AEOPrompt.Source.MANUAL
        )
        check = AEOCitationCheck.objects.for_team(self.team.id).create(
            team=self.team,
            prompt=prompt,
            run_id=uuid.uuid4(),
            prompt_text=prompt.prompt,
            prompt_source=prompt.prompt_source,
            prompt_hash=prompt.prompt_hash,
            engine="exa-answer",
            model="exa-answer",
            **fields,
        )
        if facts:
            write_facts([check])
        return check

    def _rows(self) -> dict[str, tuple[Any, ...]]:
        rows = AEOCheckBrand.objects.for_team(self.team.id).select_related("brand")
        return {
            row.brand.domain: (
                row.mentioned,
                row.cited,
                row.retrieved,
                row.first_position,
                row.citation_position,
                row.matched_by,
            )
            for row in rows
        }

    def _write(self, *checks: AEOCitationCheck) -> None:
        write_check_brands(list(checks), BrandMatcher(catalog_identities(self.team.id)))

    def test_a_check_gets_one_row_per_brand_it_names_cites_or_retrieved(self) -> None:
        self._brand("acme.com", "Acme")
        self._brand("globex.com", "Globex")
        self._brand("initech.com", "Initech")
        self._brand("umbrella.com", "Umbrella")
        check = self._check(
            answer_text="Acme leads, then Globex.",
            cited_urls=["https://other.example/a", "https://docs.globex.com/b"],
            top_cited_domains=["other.example", "docs.globex.com"],
            retrieved_urls=["https://initech.com/c"],
        )

        self._write(check)

        assert self._rows() == {
            "acme.com": (True, False, False, 0, None, MentionKind.NAME),
            "globex.com": (True, True, False, 17, 2, MentionKind.NAME),
            "initech.com": (False, False, True, None, None, MentionKind.RETRIEVAL),
        }
        check.refresh_from_db()
        assert check.brands_resolved_at is not None

    def test_writing_again_replaces_the_rows(self) -> None:
        self._brand("acme.com", "Acme")
        check = self._check(answer_text="Acme")
        self._write(check)

        self._write(check)

        assert AEOCheckBrand.objects.for_team(self.team.id).count() == 1

    @parameterized.expand(
        [
            ("new_alias", {"aliases": ["Roadrunner"]}, {"acme.com": True, "globex.com": True}),
            ("rename", {"name": "Roadrunner"}, {"acme.com": True, "globex.com": True}),
            ("no_change", {}, {"globex.com": True}),
        ]
    )
    def test_a_brand_edit_resolves_only_that_brand_again(
        self, _name: str, change: dict[str, Any], expected: dict[str, bool]
    ) -> None:
        acme = self._brand("acme.com", "Acme Inc")
        self._brand("globex.com", "Globex")
        check = self._check(answer_text="Roadrunner and Globex")
        enrich_check_brands(self.team.id)
        assert not has_stale_brands(self.team.id)
        # A row the pass must leave alone: resolving one brand never rewrites another's.
        AEOCheckBrand.objects.for_team(self.team.id).filter(brand__domain="globex.com").update(first_position=99)

        acme.refresh_from_db()
        for field, value in change.items():
            setattr(acme, field, value)
        acme.save()
        assert has_stale_brands(self.team.id) == bool(change)
        resolve_stale_brands(self.team.id)

        rows = AEOCheckBrand.objects.for_team(self.team.id).filter(citation_check=check)
        assert {row.brand.domain: row.mentioned for row in rows.select_related("brand")} == expected
        assert rows.get(brand__domain="globex.com").first_position == 99
        assert not has_stale_brands(self.team.id)

    def test_the_backfill_resolves_old_checks_and_catalogs_every_cited_domain(self) -> None:
        self._brand("acme.com", "Acme", kind=BrandKind.OWN)
        # Recorded before the citation rows existed, which the catalog sync reads.
        old = self._check(
            facts=False,
            answer_text="Acme or Hooli?",
            cited_urls=["https://www.hooli.com/x", "https://news.ycombinator.com/item"],
            top_cited_domains=["www.hooli.com", "news.ycombinator.com"],
        )
        assert has_unresolved_checks(self.team.id)

        result = enrich_check_brands(self.team.id)
        again = enrich_check_brands(self.team.id)

        assert result.brands_added == 2
        assert set(AEOBrand.objects.for_team(self.team.id).values_list("domain", "kind")) == {
            ("acme.com", BrandKind.OWN),
            ("hooli.com", BrandKind.UNKNOWN),
            ("news.ycombinator.com", BrandKind.PUBLISHER),
        }
        assert self._rows() == {
            "acme.com": (True, False, False, 0, None, MentionKind.NAME),
            "hooli.com": (True, True, False, 8, 1, MentionKind.NAME),
            "news.ycombinator.com": (False, True, False, None, 2, MentionKind.CITATION),
        }
        assert not has_unresolved_checks(self.team.id)
        assert again.unresolved.checks == 0 and again.stale.brands == 0
        old.refresh_from_db()
        assert old.brands_resolved_at is not None

    def test_a_newer_check_without_rows_is_found_and_resolved(self) -> None:
        self._brand("acme.com", "Acme")
        self._check(answer_text="Acme")
        enrich_check_brands(self.team.id)
        # A check whose rows the runner failed to write, newer than the resolved ones.
        newer = self._check(answer_text="Acme again")

        assert has_unresolved_checks(self.team.id)
        enrich_check_brands(self.team.id)

        assert not has_unresolved_checks(self.team.id)
        assert AEOCheckBrand.objects.for_team(self.team.id).filter(citation_check=newer).count() == 1

    def test_editing_a_parent_brand_leaves_a_subdomain_site_with_its_own_brand(self) -> None:
        parent = self._brand("ycombinator.com", "Y Combinator")
        self._brand("news.ycombinator.com", "Hacker News", kind=BrandKind.PUBLISHER)
        self._check(
            answer_text="Read the thread.",
            cited_urls=["https://news.ycombinator.com/item"],
            top_cited_domains=["news.ycombinator.com"],
            retrieved_urls=["https://news.ycombinator.com/item"],
        )
        enrich_check_brands(self.team.id)
        parent.aliases = ["YC"]
        parent.save()

        resolve_stale_brands(self.team.id)

        assert self._rows() == {"news.ycombinator.com": (False, True, True, None, 1, MentionKind.CITATION)}

    def test_the_backfill_command_skips_a_team_whose_pass_is_running(self) -> None:
        self._brand("acme.com", "Acme")
        self._check(answer_text="Acme")
        lock = enrich_lock(self.team.id, timeout=60)
        assert lock.acquire(blocking=False)
        try:
            output = StringIO()
            call_command("backfill_aeo_check_brands", team_id=self.team.id, stdout=output)
        finally:
            lock.release()

        assert "skipped" in output.getvalue()
        assert has_unresolved_checks(self.team.id)

    @parameterized.expand([("same_names_resume", False, 2), ("edited_again_starts_over", True, 3)])
    def test_a_pass_stopped_by_its_time_limit_resumes_where_it_stopped(
        self, _name: str, edit_again: bool, checks_read_after: int
    ) -> None:
        acme = self._brand("acme.com", "Acme Inc")
        for text in ("Roadrunner one.", "Roadrunner two.", "Roadrunner three."):
            self._check(answer_text=text)
        enrich_check_brands(self.team.id)
        acme.refresh_from_db()
        acme.aliases = ["Roadrunner"]
        acme.save()
        write = check_brands.write_check_brands
        pages: list[int] = []

        def stop_after_the_first_page(*args: Any, **kwargs: Any) -> int:
            if pages:
                raise SoftTimeLimitExceeded()
            pages.append(1)
            return write(*args, **kwargs)

        with (
            patch.object(check_brands, "RESOLVE_BATCH_SIZE", 1),
            patch.object(check_brands, "write_check_brands", side_effect=stop_after_the_first_page),
            self.assertRaises(SoftTimeLimitExceeded),
        ):
            resolve_stale_brands(self.team.id)
        assert has_stale_brands(self.team.id)
        if edit_again:
            acme.refresh_from_db()
            acme.aliases = ["Roadrunner", "Acme"]
            acme.save()

        result = resolve_stale_brands(self.team.id)

        assert result.checks == checks_read_after
        assert AEOCheckBrand.objects.for_team(self.team.id).filter(brand=acme, mentioned=True).count() == 3
        assert not has_stale_brands(self.team.id)

    @parameterized.expand([("a_newer_name", ["Coyote"]), ("back_to_the_old_names", [])])
    def test_a_pass_that_outlived_its_lock_never_writes_over_a_newer_pass(self, _name: str, aliases: list[str]) -> None:
        acme = self._brand("acme.com", "Acme Inc")
        for text in ("Roadrunner one.", "Roadrunner two.", "Roadrunner three."):
            self._check(answer_text=text)
        enrich_check_brands(self.team.id)
        acme.refresh_from_db()
        acme.aliases = ["Roadrunner"]
        acme.save()
        write = check_brands.write_check_brands
        newer_pass_ran: list[bool] = []

        def a_newer_pass_runs_after_the_first_page(*args: Any, **kwargs: Any) -> int:
            written = write(*args, **kwargs)
            if not newer_pass_ran:
                newer_pass_ran.append(True)
                acme.refresh_from_db()
                acme.aliases = aliases
                acme.save()
                resolve_stale_brands(self.team.id)
            return written

        with (
            patch.object(check_brands, "RESOLVE_BATCH_SIZE", 1),
            patch.object(check_brands, "write_check_brands", side_effect=a_newer_pass_runs_after_the_first_page),
        ):
            resolve_stale_brands(self.team.id)

        assert not AEOCheckBrand.objects.for_team(self.team.id).filter(brand=acme).exists()
        assert not has_stale_brands(self.team.id)

    def test_a_common_word_brand_is_written_a_few_checks_at_a_time(self) -> None:
        self._brand("the.example", "The")
        checks = [self._check(answer_text="The " * 1000) for _ in range(5)]

        with (
            patch.object(check_brands, "WRITE_CHUNK_CHECKS", 2),
            CaptureQueriesContext(connection) as queries,
        ):
            self._write(*checks)

        inserts = [
            q["sql"] for q in queries.captured_queries if q["sql"].startswith('INSERT INTO "posthog_aeo_check_brand"')
        ]
        assert len(inserts) == 3
        rows = AEOCheckBrand.objects.for_team(self.team.id)
        assert rows.count() == 5
        assert {len(row.mentions) for row in rows} == {check_brands.MAX_STORED_MENTIONS}

    def test_a_brand_resolved_with_a_one_character_name_is_resolved_again_without_it(self) -> None:
        brand = self._brand("x.com", "X")
        check = self._check(answer_text="x marks the spot")
        AEOCheckBrand.objects.for_team(self.team.id).create(
            team=self.team,
            citation_check=check,
            brand=brand,
            created_at=check.created_at,
            mentioned=True,
            cited=False,
            retrieved=False,
            first_position=0,
            answer_length=16,
            matched_by=MentionKind.NAME,
            mentions=[{"surface": "x", "kind": "name", "start": 0}],
        )
        AEOCitationCheck.objects.for_team(self.team.id).filter(id=check.id).update(brands_resolved_at=check.created_at)
        old_key = hashlib.sha256(json.dumps(["x", [], "x.com"]).encode()).hexdigest()[:16]
        AEOBrand.objects.for_team(self.team.id).filter(id=brand.id).update(mentions_key=old_key)

        assert has_stale_brands(self.team.id)
        resolve_stale_brands(self.team.id)

        assert not has_stale_brands(self.team.id)
        assert not AEOCheckBrand.objects.for_team(self.team.id).filter(mentioned=True).exists()

    def test_a_new_matcher_version_resolves_every_brand_again(self) -> None:
        self._brand("acme.com", "Acme")
        check = self._check(answer_text="Acme ([acme.com](https://acme.com/a))")
        with patch.object(check_brands, "MATCHER_VERSION", check_brands.MATCHER_VERSION - 1):
            enrich_check_brands(self.team.id)
        AEOCheckBrand.objects.for_team(self.team.id).update(first_position=6)

        assert has_stale_brands(self.team.id)
        resolve_stale_brands(self.team.id)

        assert AEOCheckBrand.objects.for_team(self.team.id).get(citation_check=check).first_position == 0
        assert not has_stale_brands(self.team.id)

    @parameterized.expand(
        [
            ("competitors_named_first_count", "Globex and Initech beat Acme.", 3),
            ("several_own_brands_count_as_one", "Globex, then Acme Cloud, then Acme.", 2),
            ("own_brand_first", "Acme beats Globex.", 1),
            ("ignored_and_other_kinds_never_count", "Umbrella and Hooli beat Acme.", 1),
            ("no_own_brand", "Globex only.", None),
        ]
    )
    def test_a_check_stores_its_mention_place(self, _name: str, text: str, place: int | None) -> None:
        self._brand("acme.com", "Acme", kind=BrandKind.OWN)
        self._brand("acmecloud.com", "Acme Cloud", kind=BrandKind.OWN)
        self._brand("globex.com", "Globex", kind=BrandKind.COMPETITOR)
        self._brand("initech.com", "Initech", kind=BrandKind.COMPETITOR, status=BrandStatus.CONFIRMED)
        self._brand("umbrella.com", "Umbrella", kind=BrandKind.COMPETITOR, status=BrandStatus.IGNORED)
        self._brand("hooli.com", "Hooli", kind=BrandKind.PUBLISHER)
        check = self._check(answer_text=text)

        self._write(check)

        check.refresh_from_db()
        assert check.mention_place == place

    @parameterized.expand(
        [
            ("competitor_added", None, BrandStatus.SUGGESTED, 3),
            ("competitor_ignored", BrandStatus.SUGGESTED, BrandStatus.IGNORED, 2),
            ("competitor_unignored", BrandStatus.IGNORED, BrandStatus.CONFIRMED, 3),
        ]
    )
    def test_a_catalog_change_moves_the_stored_mention_place(
        self, _name: str, before: str | None, after: str, place: int
    ) -> None:
        self._brand("acme.com", "Acme", kind=BrandKind.OWN)
        self._brand("globex.com", "Globex", kind=BrandKind.COMPETITOR)
        initech = self._brand("initech.com", "Initech", kind=BrandKind.COMPETITOR, status=before) if before else None
        check = self._check(answer_text="Globex and Initech beat Acme.")
        enrich_check_brands(self.team.id)
        check.refresh_from_db()
        assert check.mention_place == (3 if before == BrandStatus.SUGGESTED else 2)

        if initech is None:
            self._brand("initech.com", "Initech", kind=BrandKind.COMPETITOR, status=after)
        else:
            api.update_brand(self.team.id, str(initech.id), BrandUpdate(status=BrandStatus(after)))
        assert has_stale_brands(self.team.id)
        enrich_check_brands(self.team.id)

        check.refresh_from_db()
        assert check.mention_place == place

    def test_a_failed_check_is_resolved_without_rows(self) -> None:
        self._brand("acme.com", "Acme")
        self._check(check_failed=True, answer_text=None)

        enrich_check_brands(self.team.id)

        assert not has_unresolved_checks(self.team.id)
        assert AEOCheckBrand.objects.for_team(self.team.id).count() == 0


@pytest.mark.django_db(transaction=True)
def test_a_newer_pass_takes_a_brand_over_only_between_pages_of_an_older_one(team: Team) -> None:
    prompt = AEOPrompt.objects.for_team(team.id).create(
        team=team, prompt="best tool?", prompt_hash="h", prompt_source=AEOPrompt.Source.MANUAL
    )
    acme = AEOBrand.objects.for_team(team.id).create(
        team=team, name="Acme Inc", domain="acme.com", source=BrandSource.MANUAL
    )
    for text in ("Roadrunner one.", "Roadrunner two.", "Roadrunner three."):
        check = AEOCitationCheck.objects.for_team(team.id).create(
            team=team,
            prompt=prompt,
            run_id=uuid.uuid4(),
            prompt_text=prompt.prompt,
            prompt_source=prompt.prompt_source,
            prompt_hash=prompt.prompt_hash,
            engine="exa-answer",
            model="exa-answer",
            answer_text=text,
        )
        write_facts([check])
    enrich_check_brands(team.id)
    acme.aliases = ["Roadrunner"]
    acme.save()
    newer_pid: Queue[int] = Queue()

    def newer_pass() -> None:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                newer_pid.put(cursor.fetchone()[0])
            AEOBrand.objects.for_team(team.id).filter(id=acme.id).update(aliases=["Coyote"])
            resolve_stale_brands(team.id)
        finally:
            connection.close()

    match = check_brands.check_brand_rows
    started: list[Future[None]] = []

    def start_the_newer_pass_while_matching(*args: Any, **kwargs: Any) -> list[AEOCheckBrand]:
        if not started:
            started.append(pool.submit(newer_pass))
            pid = newer_pid.get(timeout=10)
            # Let the newer pass run until it finishes or waits on this pass's lock.
            deadline = monotonic() + 10
            with connection.cursor() as cursor:
                while not started[0].done() and monotonic() < deadline:
                    cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [connection_pid(), pid])
                    if cursor.fetchone()[0]:
                        break
        return match(*args, **kwargs)

    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        patch.object(check_brands, "RESOLVE_BATCH_SIZE", 1),
        patch.object(check_brands, "check_brand_rows", side_effect=start_the_newer_pass_while_matching),
    ):
        resolve_stale_brands(team.id)
        started[0].result(timeout=15)

    assert not AEOCheckBrand.objects.for_team(team.id).filter(brand=acme).exists()
    assert not has_stale_brands(team.id)


def connection_pid() -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        return cursor.fetchone()[0]


class TestBrandEditPass(BaseTest):
    def _brand(self, domain: str, name: str, **fields: Any) -> AEOBrand:
        return AEOBrand.objects.for_team(self.team.id).create(
            team=self.team, name=name, domain=domain, source=BrandSource.MANUAL, **fields
        )

    def _check(self, answer_text: str, **fields: Any) -> AEOCitationCheck:
        prompts = AEOPrompt.objects.for_team(self.team.id)
        prompt = prompts.first() or prompts.create(
            team=self.team, prompt="best tool?", prompt_hash="h", prompt_source=AEOPrompt.Source.MANUAL
        )
        check = AEOCitationCheck.objects.for_team(self.team.id).create(
            team=self.team,
            prompt=prompt,
            run_id=uuid.uuid4(),
            prompt_text=prompt.prompt,
            prompt_source=prompt.prompt_source,
            prompt_hash=prompt.prompt_hash,
            engine="exa-answer",
            model="exa-answer",
            answer_text=answer_text,
            **fields,
        )
        write_facts([check])
        return check

    def _history(self) -> None:
        self.acme = self._brand("acme.com", "Acme Inc")
        self._brand("globex.com", "Globex")
        self._check("Roadrunner leads, then Globex.")
        self._check("Nothing about anyone.")
        self._check("See ROADRUNNER.example and acme.com/pricing.")
        self._check(
            "Cited only.", cited_urls=["https://other.example/a"], top_cited_domains=["other.example", "docs.acme.com"]
        )
        self._check("Retrieved only.", retrieved_urls=["https://www.acme.com/x"])
        self._check("The \u212aayak app.")
        self._check("Acme Inc is popular.")
        self._check("Unrelated filler text.")
        self._check("Sources only.", cited_urls=["https://docs.roadrunner.example/a"])
        self._check("Sources only.", retrieved_urls=["https://roadrunner.example/b"])
        enrich_check_brands(self.team.id)

    def _rows(self) -> set[tuple[Any, ...]]:
        return {
            (
                row.citation_check_id,
                row.brand_id,
                row.mentioned,
                row.cited,
                row.retrieved,
                row.first_position,
                row.citation_position,
                row.matched_by,
            )
            for row in AEOCheckBrand.objects.for_team(self.team.id)
        }

    def _every_check_matched_again(self) -> set[tuple[Any, ...]]:
        matcher = BrandMatcher(catalog_identities(self.team.id))
        return {
            (
                check.id,
                match.brand_id,
                match.mentioned,
                match.cited,
                match.retrieved,
                match.first_position,
                match.citation_position,
                match.matched_by,
            )
            for check in AEOCitationCheck.objects.for_team(self.team.id)
            for match in matcher.match(check)
        }

    @parameterized.expand(
        [
            ("new_alias", {}, {"aliases": ["Roadrunner"]}, 6),
            ("rename_drops_the_old_name", {}, {"name": "Roadrunner"}, 6),
            ("removed_alias_drops_its_rows", {"aliases": ["Roadrunner"]}, {"aliases": []}, 6),
            ("name_outside_ascii_reads_every_check", {}, {"aliases": ["Röadrunner"]}, 10),
            ("kelvin_sign_folds_to_k", {}, {"aliases": ["kayak"]}, 5),
        ]
    )
    def test_the_edit_pass_writes_what_matching_every_check_again_writes(
        self, _name: str, before: dict[str, Any], change: dict[str, Any], checks_read: int
    ) -> None:
        self._history()
        for fields in (before, change):
            self.acme.refresh_from_db()
            for field, value in fields.items():
                setattr(self.acme, field, value)
            self.acme.save()
            result = resolve_stale_brands(self.team.id)

        assert self._rows() == self._every_check_matched_again()
        assert result.checks == checks_read
        assert not has_stale_brands(self.team.id)

    def test_a_kelvin_sign_in_a_retrieved_url_reaches_the_brand_of_its_host(self) -> None:
        self._history()
        self._check("Retrieved only.", retrieved_urls=["https://\u212aayak.example/r"])
        enrich_check_brands(self.team.id)
        self._brand("kayak.example", "Kayak")

        resolve_stale_brands(self.team.id)

        assert self._rows() == self._every_check_matched_again()

    def test_a_group_past_the_prefilter_limit_reads_every_check(self) -> None:
        self._history()
        self._brand("roadrunner.example", "Roadrunner")

        with patch.object(check_brands, "MAX_PREFILTER_TERMS", 1):
            result = resolve_stale_brands(self.team.id)

        assert self._rows() == self._every_check_matched_again()
        assert result.checks == 10

    def test_a_pass_stopped_before_its_first_match_resumes_below_the_ranges_it_read(self) -> None:
        acme = self._brand("acme.com", "Acme Inc")
        self._check("Roadrunner, at last.")
        for _ in range(4):
            self._check("Unrelated filler text.")
        enrich_check_brands(self.team.id)
        acme.refresh_from_db()
        acme.aliases = ["Roadrunner"]
        acme.save()

        with (
            patch.object(check_brands, "SCAN_BATCH_SIZE", 2),
            patch.object(check_brands, "write_check_brands", side_effect=SoftTimeLimitExceeded),
            self.assertRaises(SoftTimeLimitExceeded),
        ):
            resolve_stale_brands(self.team.id)

        acme.refresh_from_db()
        oldest_filler = AEOCitationCheck.objects.for_team(self.team.id).order_by("created_at", "id")[1]
        assert (acme.mentions_resolved_before, acme.mentions_resolved_before_id) == (
            oldest_filler.created_at,
            oldest_filler.id,
        )
        with patch.object(check_brands, "SCAN_BATCH_SIZE", 2):
            result = resolve_stale_brands(self.team.id)
        assert result.checks == 1
        assert AEOCheckBrand.objects.for_team(self.team.id).filter(brand=acme, mentioned=True).count() == 1
        assert not has_stale_brands(self.team.id)

    def test_a_name_that_overlaps_another_brand_resolves_that_brand_again(self) -> None:
        google = self._brand("google.com", "Google")
        self._check("Google Analytics 4 is free.")
        self._check("Google Analytics is free.")
        self._check("Nothing about anyone.")
        enrich_check_brands(self.team.id)

        analytics = self._brand("analytics.example", "Google Analytics 4")
        resolve_stale_brands(self.team.id)

        assert self._rows() == self._every_check_matched_again()
        assert AEOCheckBrand.objects.for_team(self.team.id).filter(brand=google).count() == 1

        api.update_brand(self.team.id, str(analytics.id), BrandUpdate(name="GA Four"))
        resolve_stale_brands(self.team.id)

        assert self._rows() == self._every_check_matched_again()
        assert AEOCheckBrand.objects.for_team(self.team.id).filter(brand=google).count() == 2
        assert not has_stale_brands(self.team.id)

    def test_a_brand_new_to_the_catalog_gets_its_history(self) -> None:
        self._history()
        self._brand("roadrunner.example", "Roadrunner")

        result = resolve_stale_brands(self.team.id)

        assert self._rows() == self._every_check_matched_again()
        assert result.checks == 5
