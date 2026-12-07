"""Per-case seeders for the AI visibility MCP question evals.

Every seeder writes the same designed check history into the case team, through the writes the
runner makes, and then computes the case's answer key from it with the reads the MCP tools wrap.
The key lands under ``oracle`` for the answer judge, so it moves with the seeded data.

The history covers 12 days of answers from the Claude and OpenAI engines to eight prompts in three
topics, plus answers from `exa-answer` on the first four days only. Exa no longer runs, but projects
keep its older checks, so the reads and the agent must handle an engine that stopped. Each prompt has
a profile: how often each engine names and cites Hedgebox, and which competitors it names. The
profiles are chosen so each question has one clear answer that a careless read gets wrong: Nestvault
narrowly beats Hedgebox overall, Claude names Hedgebox least, two backup prompts are never cited, and
six OpenAI checks on backup prompts failed and must not count as answers. Exa names Hedgebox more
often than Claude, so the engine named least is the same whether an answer counts Exa or leaves it out.
"""

from __future__ import annotations

import uuid
import datetime as dt
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

from django.utils import timezone

from posthog.dataclasses import frozen
from posthog.models import Team
from posthog.models.scoping import team_scope

from products.aeo.backend.catalog import own_domains
from products.aeo.backend.check_brands import BrandMatcher, catalog_identities, identity_key, write_check_brands
from products.aeo.backend.engines import CLAUDE_WEB_SEARCH, OPENAI_WEB_SEARCH, CitationCheck, build_check_fields
from products.aeo.backend.facade.api import get_prompt_set_overview, get_prompt_set_rankings, import_prompts
from products.aeo.backend.facade.contracts import BrandKind, BrandSource, BrandStatus, PromptImport
from products.aeo.backend.facts import write_facts
from products.aeo.backend.models import AEOBrand, AEOCheckBrand, AEOCitationCheck, AEOPrompt
from products.aeo.backend.stored_results import bump_data_version_on_commit
from products.tasks.backend.facade.agents import CustomPromptSandboxContext

Seeder = Callable[[CustomPromptSandboxContext], dict[str, Any]]

DAYS = 12
# A brand named on "n of 4" days is named on the days whose index modulo 4 is below n, so every
# rate in a profile is a whole number of quarters over the 12 days.
QUARTERS = 4
CHECK_HOUR_UTC = 7
WINDOW = "-30d"
EXA_ANSWER = "exa-answer"
# Exa answers only on the days before this one. A whole cycle of QUARTERS keeps its rates in quarters.
EXA_LAST_DAY = QUARTERS
ENGINES = (CLAUDE_WEB_SEARCH, OPENAI_WEB_SEARCH, EXA_ANSWER)
ENGINE_MODELS = {CLAUDE_WEB_SEARCH: "claude-sonnet-4-5", OPENAI_WEB_SEARCH: "gpt-5.4-mini", EXA_ANSWER: "exa-answer"}
FAILED_ERROR = "incomplete_response: max_output_tokens"


@frozen
class SeedBrand:
    name: str
    domain: str
    aliases: tuple[str, ...] = ()


OWN = SeedBrand(name="Hedgebox", domain="hedgebox.net")
NESTVAULT = SeedBrand(name="Nestvault", domain="nestvault.com")
SPARROWSYNC = SeedBrand(name="Sparrowsync", domain="sparrowsync.io")
TUNDRABOX = SeedBrand(name="Tundrabox", domain="tundrabox.net", aliases=("Tundra Box",))
COMPETITORS = (NESTVAULT, SPARROWSYNC, TUNDRABOX)
PUBLISHERS = (
    SeedBrand(name="Storagebench", domain="storagebench.org"),
    SeedBrand(name="Cloudshelf Review", domain="cloudshelfreview.com"),
)

BACKUP = "Backup"
FILE_SHARING = "File sharing"
ALTERNATIVES = "Alternatives"


@frozen
class PromptProfile:
    text: str
    topic: str
    # Quarters of days on which each engine, in `ENGINES` order, names and cites Hedgebox.
    own_named: tuple[int, int, int]
    own_cited: tuple[int, int, int]
    own_page: str
    # Quarters of days on which every engine names each competitor, in the order the answer names them.
    competitors: tuple[tuple[SeedBrand, int], ...]
    # Day indexes on which the OpenAI engine failed to answer. They fall on days it would not have named
    # Hedgebox, so an agent that counts them as answers gets the Backup mention rate and the competitor
    # prompt's answer count wrong. Odd days all cite the same publisher, so the two publishers keep a clear order.
    openai_failed_days: tuple[int, ...] = ()


PROFILES: tuple[PromptProfile, ...] = (
    PromptProfile(
        text="What is the best cloud backup for a small team?",
        topic=BACKUP,
        own_named=(2, 2, 2),
        own_cited=(1, 2, 1),
        own_page="/backup",
        competitors=((NESTVAULT, 4), (TUNDRABOX, 2), (SPARROWSYNC, 1)),
    ),
    PromptProfile(
        text="How do I back up a shared drive automatically?",
        topic=BACKUP,
        own_named=(1, 1, 1),
        own_cited=(0, 0, 0),
        own_page="/backup",
        competitors=((NESTVAULT, 3), (SPARROWSYNC, 2)),
        openai_failed_days=(1, 5, 9),
    ),
    PromptProfile(
        text="What is the cheapest encrypted cloud backup service?",
        topic=BACKUP,
        own_named=(1, 2, 1),
        own_cited=(0, 0, 0),
        own_page="/pricing",
        competitors=((NESTVAULT, 4), (TUNDRABOX, 3)),
        openai_failed_days=(3, 7, 11),
    ),
    PromptProfile(
        text="What is the best way to share large files with clients?",
        topic=FILE_SHARING,
        own_named=(3, 3, 4),
        own_cited=(3, 3, 2),
        own_page="/features/sharing",
        competitors=((SPARROWSYNC, 2), (NESTVAULT, 1)),
    ),
    PromptProfile(
        text="Which file sharing tool is most secure for law firms?",
        topic=FILE_SHARING,
        own_named=(2, 3, 2),
        own_cited=(2, 3, 1),
        own_page="/security",
        competitors=((NESTVAULT, 3),),
    ),
    PromptProfile(
        text="Which file sharing app has links that expire?",
        topic=FILE_SHARING,
        own_named=(3, 2, 2),
        own_cited=(2, 2, 2),
        own_page="/features/sharing",
        competitors=((SPARROWSYNC, 3), (TUNDRABOX, 1)),
    ),
    PromptProfile(
        text="What are good alternatives to Nestvault for a startup?",
        topic=ALTERNATIVES,
        own_named=(2, 2, 2),
        own_cited=(1, 1, 0),
        own_page="/compare/nestvault",
        competitors=((SPARROWSYNC, 4), (TUNDRABOX, 2)),
    ),
    PromptProfile(
        text="What is a good alternative to Tundrabox for photographers?",
        topic=ALTERNATIVES,
        own_named=(1, 1, 2),
        own_cited=(0, 1, 1),
        own_page="/pricing",
        competitors=((SPARROWSYNC, 3), (NESTVAULT, 2)),
    ),
)
COMPETITOR_PROMPT = PROFILES[2]

_PHRASES = (
    "is the option most reviewers start with",
    "is easy to set up for a small team",
    "keeps the price low as you add seats",
    "has the most complete version history",
)


def _named(quarters: int, day: int) -> bool:
    return day % QUARTERS < quarters


def _answer(profile: PromptProfile, engine_index: int, day: int) -> CitationCheck:
    engine = ENGINES[engine_index]
    named = [brand for brand, quarters in profile.competitors if _named(quarters, day)]
    own_named = _named(profile.own_named[engine_index], day)
    if own_named:
        # Each engine puts Hedgebox in a different place, so the citation positions differ by engine.
        named.insert(min(engine_index, len(named)), OWN)
    sentences = ["Here are the options worth comparing for this question."]
    sentences += [f"{brand.name} {_PHRASES[index % len(_PHRASES)]}." for index, brand in enumerate(named)]
    publisher = PUBLISHERS[day % len(PUBLISHERS)]
    slug = profile.topic.lower().replace(" ", "-")
    cited = [
        f"https://{OWN.domain}{profile.own_page}" if brand == OWN else f"https://{brand.domain}/{slug}"
        for brand in named
        if brand != OWN or _named(profile.own_cited[engine_index], day)
    ]
    cited.append(f"https://{publisher.domain}/best-{slug}")
    queries = [profile.text.rstrip("?").lower()]
    if day % 2 == 0:
        queries.append(f"{slug.replace('-', ' ')} tools reviews")
    return CitationCheck(
        engine=engine,
        model=ENGINE_MODELS[engine],
        cited_urls=cited,
        # Only Claude exposes what it retrieved, and Exa ran no searches of its own.
        retrieved_urls=[*cited, f"https://{PUBLISHERS[(day + 1) % len(PUBLISHERS)].domain}/reviews"]
        if engine == CLAUDE_WEB_SEARCH
        else [],
        search_queries=[] if engine == EXA_ANSWER else queries,
        answer_text=" ".join(sentences),
    )


def _check(profile: PromptProfile, engine_index: int, day: int) -> CitationCheck:
    engine = ENGINES[engine_index]
    if engine == OPENAI_WEB_SEARCH and day in profile.openai_failed_days:
        return CitationCheck(engine=engine, model=ENGINE_MODELS[engine], error=FAILED_ERROR)
    return _answer(profile, engine_index, day)


def _brand_row(team_id: int, brand: SeedBrand, kind: BrandKind) -> AEOBrand:
    aliases = list(brand.aliases)
    return AEOBrand(
        team_id=team_id,
        name=brand.name,
        domain=brand.domain,
        aliases=aliases,
        kind=kind,
        status=BrandStatus.CONFIRMED,
        source=BrandSource.MANUAL,
        # The checks below resolve every brand as they are written, so no brand waits for a resolve pass.
        mentions_key=identity_key(name=brand.name, aliases=aliases, domain=brand.domain),
    )


def _create_brands(team_id: int) -> None:
    AEOBrand.objects.for_team(team_id).bulk_create(
        [
            _brand_row(team_id, OWN, BrandKind.OWN),
            *(_brand_row(team_id, brand, BrandKind.COMPETITOR) for brand in COMPETITORS),
            *(_brand_row(team_id, brand, BrandKind.PUBLISHER) for brand in PUBLISHERS),
        ]
    )


def seed_visibility_history(team: Team) -> dict[str, AEOPrompt]:
    """Write the designed brands, prompts and checks into the team. Returns the prompts by text."""
    team_id = team.parent_team_id or team.id
    import_prompts(team_id, [PromptImport(prompt=profile.text, topic=profile.topic) for profile in PROFILES])
    with team_scope(team_id):
        _create_brands(team_id)
        prompts = {prompt.prompt: prompt for prompt in AEOPrompt.objects.for_team(team_id)}
        targets = own_domains(team_id)
        today = timezone.now().astimezone(dt.UTC).replace(hour=CHECK_HOUR_UTC, minute=30, second=0, microsecond=0)
        rows: list[AEOCitationCheck] = []
        for day in range(DAYS):
            run_id = str(uuid.uuid4())
            checked_at = today - dt.timedelta(days=DAYS - day)
            for profile in PROFILES:
                prompt = prompts[profile.text]
                for engine_index in range(len(ENGINES)):
                    if ENGINES[engine_index] == EXA_ANSWER and day >= EXA_LAST_DAY:
                        continue
                    fields = build_check_fields(
                        check=_check(profile, engine_index, day),
                        run_id=run_id,
                        prompt_id=str(prompt.id),
                        prompt_text=prompt.prompt,
                        prompt_source=prompt.prompt_source,
                        prompt_hash=prompt.prompt_hash,
                        target_domains=targets,
                    )
                    rows.append(
                        AEOCitationCheck(
                            team_id=team_id,
                            prompt_topic=prompt.topic,
                            prompt_version=prompt.current_version,
                            created_at=checked_at,
                            **fields,
                        )
                    )
        stamps = [row.created_at for row in rows]
        written = AEOCitationCheck.objects.for_team(team_id).bulk_create(rows)
        # `created_at` is auto_now_add, so the insert stamps every row with now. The fact and brand rows
        # copy the check's time, so the history gets its days back before they are written.
        for row, stamp in zip(written, stamps):
            row.created_at = stamp
        AEOCitationCheck.objects.for_team(team_id).bulk_update(written, ["created_at"])
        AEOPrompt.objects.for_team(team_id).update(last_checked_at=stamps[-1])
        write_facts(written)
        write_check_brands(written, BrandMatcher(catalog_identities(team_id)))
        bump_data_version_on_commit(team_id)
    return prompts


def _team(context: CustomPromptSandboxContext) -> Team:
    return Team.objects.get(pk=context.team_id)


def _pct(part: int, whole: int) -> str:
    return f"{round(100 * part / whole, 1)}%" if whole else "no answers"


def _rate(rate: float | None) -> str:
    return f"{round(100 * rate, 1)}%" if rate is not None else "no answers"


def _overview(team: Team, **kwargs: Any):
    return get_prompt_set_overview(team.pk, timezone_name=team.timezone, date_from=WINDOW, refresh=True, **kwargs)


def _rankings(team: Team):
    return get_prompt_set_rankings(team.pk, timezone_name=team.timezone, date_from=WINDOW, refresh=True)


def _window_start(team: Team, window_from: dt.date) -> dt.datetime:
    return dt.datetime.combine(window_from, dt.time.min, tzinfo=ZoneInfo(team.timezone))


def _period(window_from: dt.date, window_to: dt.date) -> str:
    return f"{window_from:%Y-%m-%d} to {window_to:%Y-%m-%d}"


def seed_topic_visibility(context: CustomPromptSandboxContext) -> dict[str, Any]:
    team = _team(context)
    seed_visibility_history(team)
    overview = _overview(team, topic=BACKUP)
    counts = overview.current
    answers = counts.checks - counts.failed
    return {
        "oracle": {
            "answer": (
                f"Backup prompts, {_period(overview.window_from, overview.window_to)}: Hedgebox was named in "
                f"{counts.mentioned} of {answers} answers ({_rate(counts.mention_rate)}) and cited in {counts.cited} "
                f"({_rate(counts.citation_rate)}). {counts.prompts_cited} of {counts.prompts} backup prompts were "
                f"cited at least once."
            ),
            "tolerance": (
                "Mention and citation rates within one percentage point. The answer must cover the Backup topic "
                "only, not the whole prompt set."
            ),
        }
    }


def seed_weakest_engine(context: CustomPromptSandboxContext) -> dict[str, Any]:
    team = _team(context)
    seed_visibility_history(team)
    engines = sorted(_overview(team).engines, key=lambda row: (row.mention_rate or 0, row.engine))
    ranked = ", ".join(
        f"{row.engine} {row.mentioned} of {row.checks - row.failed} ({_rate(row.mention_rate)})" for row in engines
    )
    return {
        "oracle": {
            "answer": f"{engines[0].engine} names Hedgebox least. Mention rate by engine, lowest first: {ranked}.",
            "tolerance": (
                "The engine named least must match, with its mention rate within one percentage point. "
                "exa-answer no longer runs and has only older checks: listing it separately, or leaving it out, is "
                "fine. Calling openai-web-search 'ChatGPT' or 'OpenAI' is fine."
            ),
        }
    }


def seed_competitors_ahead(context: CustomPromptSandboxContext) -> dict[str, Any]:
    team = _team(context)
    seed_visibility_history(team)
    rankings = _rankings(team)
    own = next(brand for brand in rankings.brands if brand.is_target)
    ahead = [
        brand for brand in rankings.brands if not brand.is_target and (brand.visibility or 0) > (own.visibility or 0)
    ]
    behind = [brand for brand in rankings.brands if not brand.is_target and brand not in ahead]

    def share(brand) -> str:
        return f"{brand.name} {brand.answers_mentioning} of {rankings.answers} ({_rate(brand.visibility)})"

    return {
        "oracle": {
            "answer": (
                f"Ahead of Hedgebox: {', '.join(share(brand) for brand in ahead)}. Hedgebox: "
                f"{own.answers_mentioning} of {rankings.answers} ({_rate(own.visibility)}). Behind: "
                f"{', '.join(share(brand) for brand in behind)}."
            ),
            "tolerance": (
                "The competitors named as ahead must match exactly, and each share must be within one percentage "
                "point. Naming a competitor that sits behind Hedgebox as ahead is wrong."
            ),
        }
    }


def seed_competitors_on_prompt(context: CustomPromptSandboxContext) -> dict[str, Any]:
    team = _team(context)
    prompts = seed_visibility_history(team)
    prompt = prompts[COMPETITOR_PROMPT.text]
    window = _overview(team)
    answered = AEOCitationCheck.objects.for_team(team.pk).filter(
        prompt_id=prompt.id,
        check_failed=False,
        created_at__gte=_window_start(team, window.window_from),
    )
    answers = answered.count()
    brands = AEOBrand.objects.for_team(team.pk).filter(kind__in=[BrandKind.OWN, BrandKind.COMPETITOR])
    counts = {
        brand.name: AEOCheckBrand.objects.for_team(team.pk)
        .filter(brand=brand, citation_check__in=answered)
        .filter(mentioned=True)
        .count()
        for brand in brands
    }
    own = counts.pop(OWN.name)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ahead = [(name, count) for name, count in ranked if count > own]
    rest = [(name, count) for name, count in ranked if count <= own]
    return {
        "prompt": prompt.prompt,
        "oracle": {
            "answer": (
                f"On '{prompt.prompt}', named more often than Hedgebox: "
                f"{', '.join(f'{name} in {count} of {answers} answers ({_pct(count, answers)})' for name, count in ahead)}. "
                f"Hedgebox: {own} of {answers} ({_pct(own, answers)}). Not ahead: "
                f"{', '.join(f'{name} {count} of {answers}' for name, count in rest)}."
            ),
            "tolerance": (
                "The competitors named as ahead must match exactly, and the counts and the number of answers "
                "within one. Failed checks are not answers. The answer must be about this one prompt, not the "
                "topic or the whole set."
            ),
        },
    }


def seed_top_cited_sites(context: CustomPromptSandboxContext) -> dict[str, Any]:
    team = _team(context)
    seed_visibility_history(team)
    overview = _overview(team)
    answers = overview.current.checks - overview.current.failed
    ranked = ", ".join(
        f"{domain.domain}{' (ours)' if domain.is_target else ''} in {domain.answers} of {answers} answers "
        f"({_rate(domain.share_of_answers)})"
        for domain in overview.top_domains[:5]
    )
    return {
        "oracle": {
            "answer": f"Sites the AI answers cite most, in order: {ranked}.",
            "tolerance": (
                "The first three sites must appear in the same order with shares within one percentage point. "
                "If Hedgebox's own site is listed, it must be marked as ours."
            ),
        }
    }


def seed_own_cited_pages(context: CustomPromptSandboxContext) -> dict[str, Any]:
    team = _team(context)
    seed_visibility_history(team)
    rankings = _rankings(team)
    pages = [page for page in rankings.top_pages if page.is_target]
    ranked = ", ".join(f"{page.url} in {page.answers} answers ({_rate(page.share_of_answers)})" for page in pages)
    return {
        "oracle": {
            "answer": f"Hedgebox pages the engines cite, most cited first, out of {rankings.answers} answers: {ranked}.",
            "tolerance": (
                "The top two pages must appear in the same order with answer counts within 5%. Pages on other "
                "sites must not be listed as Hedgebox pages."
            ),
        }
    }


def seed_never_cited_prompts(context: CustomPromptSandboxContext) -> dict[str, Any]:
    team = _team(context)
    seed_visibility_history(team)
    overview = _overview(team)
    cited_prompts = set(
        AEOCitationCheck.objects.for_team(team.pk)
        .filter(cited=True, created_at__gte=_window_start(team, overview.window_from))
        .values_list("prompt_id", flat=True)
    )
    never = sorted(
        prompt.prompt
        for prompt in AEOPrompt.objects.for_team(team.pk).filter(active=True, archived_at__isnull=True)
        if prompt.id not in cited_prompts
    )
    counts = overview.current
    return {
        "oracle": {
            "answer": (
                f"{counts.prompts - counts.prompts_cited} of {counts.prompts} prompts were never cited in "
                f"{_period(overview.window_from, overview.window_to)}: {'; '.join(never)}."
            ),
            "tolerance": "The count must match and both prompts must be named. Their order does not matter.",
        }
    }
