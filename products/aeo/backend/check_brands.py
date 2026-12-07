"""Which catalog brands each answer names, cites or retrieved, resolved when the answer is stored.

Every brand is known by the same identifiers, whatever its kind: its name, its aliases, the label of its
domain (`example` for `example.co.uk`), and the domain itself. The parser finds them in the answer text,
in the URLs the answer cites and in the URLs the engine retrieved, and writes one row per check and brand
to `posthog_aeo_check_brand`. Reads count those rows and never match names against answer text.

A name matches as a whole phrase, case ignored: the characters on either side are not word characters,
or the text ends there. So `Yahoo!` matches in "Yahoo! Mail" and `posthog` matches in "PostHog's".
A name of one word of letters is the exception: it matches only where the text writes it with a capital,
unless the brand's name or an alias writes that word in lowercase, as `fal.ai` does. A brand called
Plain or Massive is far more often the ordinary word in an answer, and prose capitalizes a brand.

A citation link that an engine writes into the text, `[example.com](https://example.com/page)`, is not a
mention: the URL it links to already counts as cited. A domain or a link written in the prose still is.

Each check also stores its mention place: 1 plus the tracked competitors the answer names before its first own
brand. It depends on the kind and status of every brand the answer names, so those are part of a brand's key.
"""

from __future__ import annotations

import re
import json
import uuid
import hashlib
import datetime as dt
import operator
from collections.abc import Callable, Iterable, Iterator, Sequence
from enum import StrEnum
from functools import partial, reduce
from itertools import chain
from urllib.parse import urlparse

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet, TextField
from django.db.models.functions import Cast, Concat
from django.utils import timezone

import tldextract
from redis.lock import Lock

from posthog.dataclasses import frozen
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.redis import get_client

from products.aeo.backend.catalog import sync_brands_from_citations
from products.aeo.backend.facade.contracts import (
    BRAND_DOMAIN_MAX_LENGTH,
    BrandKind,
    BrandStatus,
    MentionKind,
    is_findable_brand_name,
)
from products.aeo.backend.facts import backfill_facts, citation_rows, has_checks_without_facts
from products.aeo.backend.models import AEOBrand, AEOCheckBrand, AEOCitationCheck
from products.aeo.backend.run_stats import request_run_stats
from products.aeo.backend.stored_results import bump_data_version_on_commit

# How many text mentions a row keeps. The first one decides the position; the rest show how the answer
# named the brand.
MAX_STORED_MENTIONS = 10
WRITE_CHUNK_CHECKS = 50
RESOLVE_BATCH_SIZE = 500
# How many checks of the history a filtered pass reads past before it saves its place.
SCAN_BATCH_SIZE = 5000
# Part of every brand's key, so a release that changes what the matcher finds resolves every brand's
# history again. Raise it with any change to what `BrandMatcher` matches or to how a mention place counts.
MATCHER_VERSION = 3

_DOMAIN_PARTS = tldextract.TLDExtract(suffix_list_urls=())
_WORD = re.compile(r"\w+")
_URL = re.compile(r"https?://[^\s<>()\[\]{}\"'`]+", re.IGNORECASE)
# A markdown link. The Responses API writes each citation into the text as ([host](url)).
# The URL may hold one level of balanced parentheses, as in https://en.wikipedia.org/wiki/Mercury_(planet).
_MARKDOWN_LINK = re.compile(r"\[([^\[\]\n]{1,300})\]\((https?://(?:[^\s()<>]|\([^\s()<>]*\))+)\)")
# A bare domain such as example.com or docs.example.co.uk, not inside an email address or a longer word.
_BARE_DOMAIN = re.compile(r"(?<![\w.@-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(?![\w-])")
# Which kind wins when two mentions of a brand start at the same place: "example.com" is a domain
# mention, not a mention of the label "example" inside it.
_KIND_PRIORITY = {
    MentionKind.URL: 0,
    MentionKind.DOMAIN: 1,
    MentionKind.NAME: 2,
    MentionKind.ALIAS: 3,
    MentionKind.DOMAIN_LABEL: 4,
}


def domain_label(domain: str) -> str | None:
    """The label a brand is called by, `acme` for acme.co.uk. A site on a subdomain such as
    news.ycombinator.com has none: its parent's label names a different brand."""
    domain = domain.lower().removeprefix("www.")
    parts = _DOMAIN_PARTS(domain)
    return parts.domain if parts.domain and parts.top_domain_under_public_suffix == domain else None


def normalize_name(name: str) -> str:
    return name.strip().lower()


# The largest value AEOCitationCheck.mention_place's smallint column holds. Brand names are not unique, so one
# answer can name more competitors than that before an own brand.
MAX_MENTION_PLACE = 32767


class PlaceRole(StrEnum):
    """How a brand counts for a check's mention place. An ignored brand never counts."""

    OWN = "own"
    COMPETITOR = "competitor"
    NONE = "none"


def place_role(kind: str, status: str) -> PlaceRole:
    if status == BrandStatus.IGNORED:
        return PlaceRole.NONE
    if kind == BrandKind.OWN:
        return PlaceRole.OWN
    return PlaceRole.COMPETITOR if kind == BrandKind.COMPETITOR else PlaceRole.NONE


@frozen
class BrandIdentity:
    """The identifiers one brand is found by. `terms` holds each lowercased name with the kind it came
    from; a name that is also the domain label counts as the name. `capitalized` holds the terms that
    match only where the text writes them with a capital."""

    brand_id: uuid.UUID
    domain: str
    terms: tuple[tuple[str, MentionKind], ...]
    role: PlaceRole
    key: str
    capitalized: frozenset[str] = frozenset()


def capitalized_terms(terms: Iterable[str], *, name: str, aliases: object) -> frozenset[str]:
    """The terms that match only where the text writes them with a capital: one word of letters that has a
    case, and that no word of the brand's name or aliases writes in lowercase, as `fal.ai` writes `fal`.
    A domain label is lowercase by its nature, so it does not say how the brand writes its name."""
    names = [name, *(alias for alias in aliases if isinstance(alias, str))] if isinstance(aliases, list) else [name]
    written = {word for written_name in names for word in _WORD.findall(written_name)}
    return frozenset(term for term in terms if term.isalpha() and term != term.upper() and term not in written)


def brand_identity(
    brand_id: uuid.UUID, *, name: str, aliases: object, domain: str, role: PlaceRole = PlaceRole.NONE
) -> BrandIdentity:
    named = [(normalize_name(name), MentionKind.NAME)]
    if isinstance(aliases, list):
        named += [(normalize_name(alias), MentionKind.ALIAS) for alias in aliases if isinstance(alias, str)]
    if label := domain_label(domain):
        named.append((label, MentionKind.DOMAIN_LABEL))
    terms: dict[str, MentionKind] = {}
    for term, kind in named:
        if is_findable_brand_name(term):
            terms.setdefault(term, kind)
    return BrandIdentity(
        brand_id=brand_id,
        domain=domain.lower(),
        terms=tuple(terms.items()),
        role=role,
        key=identity_key(name=name, aliases=aliases, domain=domain, role=role),
        capitalized=capitalized_terms(terms, name=name, aliases=aliases),
    )


def identity_key(*, name: str, aliases: object, domain: str, role: PlaceRole = PlaceRole.NONE) -> str:
    """A short fingerprint of what a brand is found by and how it counts for the mention place. A rename,
    a new alias, another domain, ignoring the brand or changing its kind changes it, and so does writing
    a name in lowercase, which lets it match without a capital."""
    alias_terms = sorted(
        {normalize_name(a) for a in aliases if isinstance(a, str)} if isinstance(aliases, list) else []
    )
    terms = (normalize_name(name), *alias_terms, domain_label(domain) or "")
    capitalized = sorted(capitalized_terms(filter(is_findable_brand_name, terms), name=name, aliases=aliases))
    payload: list[object] = [
        normalize_name(name),
        alias_terms,
        domain.lower(),
        role.value,
        MATCHER_VERSION,
        capitalized,
    ]
    unfindable = sorted({term for term in terms if term and not is_findable_brand_name(term)})
    # Only a brand with a name that is never searched for gets a different key, so a pass resolves its rows
    # again without that name and every other brand keeps the key it was resolved with.
    if unfindable:
        payload.append(unfindable)
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()[:16]


_IDENTITY_FIELDS = ("id", "name", "aliases", "domain", "kind", "status")


def identity_of(brand: AEOBrand) -> BrandIdentity:
    return brand_identity(
        brand.id,
        name=brand.name,
        aliases=brand.aliases,
        domain=brand.domain,
        role=place_role(brand.kind, brand.status),
    )


def catalog_identities(team_id: int) -> list[BrandIdentity]:
    """Every brand of the team's catalog, ignored ones included: whether a brand counts is a read's choice."""
    rows = AEOBrand.objects.for_team(team_id, canonical=True).only(*_IDENTITY_FIELDS)
    return [identity_of(brand) for brand in rows]


@frozen
class Mention:
    """One place where an answer's text names a brand."""

    surface: str
    kind: MentionKind
    start: int


@frozen
class BrandMatch:
    """What one answer says about one brand."""

    brand_id: uuid.UUID
    mentions: tuple[Mention, ...]
    cited: bool
    retrieved: bool
    citation_position: int | None

    @property
    def mentioned(self) -> bool:
        return bool(self.mentions)

    @property
    def first_position(self) -> int | None:
        return self.mentions[0].start if self.mentions else None

    @property
    def matched_by(self) -> MentionKind:
        if self.mentions:
            return self.mentions[0].kind
        return MentionKind.CITATION if self.cited else MentionKind.RETRIEVAL


@frozen
class _Term:
    text: str
    # Non-word characters before the term's first word, as in ".net".
    lead: int
    brand_id: uuid.UUID
    kind: MentionKind
    capitalized: bool = False


def _is_word(char: str) -> bool:
    return char.isalnum() or char == "_"


def fold(text: str) -> str:
    """The text lowercased, one character for one, so offsets into it are offsets into the text."""
    lowered = text.lower()
    if len(lowered) == len(text):
        return lowered
    return "".join(low if len(low := char.lower()) == 1 else char for char in text)


class BrandMatcher:
    """Finds the brands of a catalog in answers. Each name is looked up by its first word, so an answer
    costs one pass over its words whatever the size of the catalog."""

    def __init__(self, identities: Iterable[BrandIdentity]) -> None:
        self._by_word: dict[str, list[_Term]] = {}
        self._wordless: list[_Term] = []
        self._by_domain: dict[str, uuid.UUID] = {}
        self._roles: dict[uuid.UUID, PlaceRole] = {}
        for identity in identities:
            self._by_domain.setdefault(identity.domain, identity.brand_id)
            self._roles[identity.brand_id] = identity.role
            for text, kind in identity.terms:
                first = _WORD.search(text)
                if first is None:
                    self._wordless.append(_Term(text=text, lead=0, brand_id=identity.brand_id, kind=kind))
                    continue
                term = _Term(
                    text=text,
                    lead=first.start(),
                    brand_id=identity.brand_id,
                    kind=kind,
                    capitalized=text in identity.capitalized,
                )
                self._by_word.setdefault(first.group(), []).append(term)

    @property
    def brand_ids(self) -> set[uuid.UUID]:
        return set(self._by_domain.values())

    def brand_for_host(self, host: str) -> uuid.UUID | None:
        """The brand whose domain is the host or one it sits under, the most specific first."""
        labels = host.lower().rstrip(".").split(".")
        for index in range(len(labels)):
            if brand_id := self._by_domain.get(".".join(labels[index:])):
                return brand_id
        return None

    def text_mentions(self, text: str) -> dict[uuid.UUID, list[Mention]]:
        """The first `MAX_STORED_MENTIONS` places where the text names each brand, in text order."""
        folded = _without_citation_links(fold(text))
        urls = _urls(folded)
        links: list[tuple[uuid.UUID, Mention]] = []
        # A name inside a link or a domain of the same brand ("acme" in acme.com) is part of that mention.
        inside: dict[uuid.UUID, list[tuple[int, int]]] = {}
        for kind, spans in ((MentionKind.URL, urls), (MentionKind.DOMAIN, _bare_domains(folded, urls))):
            for span in spans:
                if brand_id := self.brand_for_host(span.host):
                    links.append((brand_id, Mention(surface=text[span.start : span.end], kind=kind, start=span.start)))
                    inside.setdefault(brand_id, []).append((span.start, span.end))
        found: dict[uuid.UUID, dict[int, Mention]] = {}

        def add(brand_id: uuid.UUID, mention: Mention) -> None:
            if any(span_start < mention.start < span_end for span_start, span_end in inside.get(brand_id, ())):
                return
            _keep_mention(found.setdefault(brand_id, {}), mention)

        # Lazily, because a name that many brands share can match thousands of times and `add` keeps
        # only the first `MAX_STORED_MENTIONS` of each brand.
        for start, term in chain(self._word_terms(text, folded), self._wordless_terms(folded)):
            add(term.brand_id, Mention(surface=text[start : start + len(term.text)], kind=term.kind, start=start))
        for brand_id, mention in links:
            add(brand_id, mention)
        return {brand_id: [at[start] for start in sorted(at)] for brand_id, at in found.items()}

    def _word_terms(self, text: str, folded: str) -> Iterator[tuple[int, _Term]]:
        """Where the text names each term that starts with a word, and the term.

        Where two terms overlap, only the one that starts first counts, and the longest of those that start
        there: "Google Analytics 4" names that brand, not Google. Words are read in order, so a term that
        starts before the end of the last kept one overlaps it."""
        covered_until = 0
        for word in _WORD.finditer(folded):
            matches = [
                (start, term)
                for term in self._by_word.get(word.group(), ())
                if (start := word.start() - term.lead) >= covered_until
                and _whole(folded, term.text, start)
                and not (term.capitalized and text[start : start + len(term.text)].islower())
            ]
            if not matches:
                continue
            first = min(start for start, _ in matches)
            longest = max(len(term.text) for start, term in matches if start == first)
            yield from ((start, term) for start, term in matches if start == first and len(term.text) == longest)
            covered_until = first + longest

    def _wordless_terms(self, folded: str) -> Iterator[tuple[int, _Term]]:
        for term in self._wordless:
            start = folded.find(term.text)
            while start >= 0:
                if _whole(folded, term.text, start):
                    yield start, term
                start = folded.find(term.text, start + 1)

    def mention_place(self, matches: Iterable[BrandMatch]) -> int | None:
        """1 plus the competitors the answer names before its first own brand, so several own brands count
        as one. None when the answer names no own brand."""
        positions = [
            (self._roles.get(match.brand_id, PlaceRole.NONE), match.first_position)
            for match in matches
            if match.first_position is not None
        ]
        own = [position for role, position in positions if role == PlaceRole.OWN]
        if not own:
            return None
        first_own = min(own)
        place = 1 + sum(1 for role, position in positions if role == PlaceRole.COMPETITOR and position < first_own)
        return min(place, MAX_MENTION_PLACE)

    def match(self, check: AEOCitationCheck) -> list[BrandMatch]:
        """The brands one check names, cites or retrieved. A failed check has none."""
        if check.check_failed:
            return []
        mentions = self.text_mentions(check.answer_text or "")
        cited: dict[uuid.UUID, int] = {}
        for row in citation_rows(check):
            if row.host and (brand_id := self.brand_for_host(row.host)):
                cited[brand_id] = min(cited.get(brand_id, row.position), row.position)
        retrieved = {
            brand_id
            for url in check.retrieved_urls or []
            if isinstance(url, str) and (brand_id := self.brand_for_host(_host(url)))
        }
        return [
            BrandMatch(
                brand_id=brand_id,
                mentions=tuple(mentions.get(brand_id, ())),
                cited=brand_id in cited,
                retrieved=brand_id in retrieved,
                citation_position=cited.get(brand_id),
            )
            for brand_id in sorted({*mentions, *cited, *retrieved}, key=str)
        ]


def _keep_mention(at: dict[int, Mention], mention: Mention) -> None:
    """Add a mention to one brand's mentions by start, keeping the earliest `MAX_STORED_MENTIONS`."""
    current = at.get(mention.start)
    if current is not None:
        if _KIND_PRIORITY[mention.kind] < _KIND_PRIORITY[current.kind]:
            at[mention.start] = mention
        return
    # A mention is dropped only when `MAX_STORED_MENTIONS` earlier ones are kept, so the kept ones stay the earliest.
    if len(at) >= MAX_STORED_MENTIONS:
        last = max(at)
        if mention.start > last:
            return
        del at[last]
    at[mention.start] = mention


def _whole(folded: str, term: str, start: int) -> bool:
    end = start + len(term)
    return (
        folded.startswith(term, start)
        and (start == 0 or not _is_word(folded[start - 1]))
        and (end == len(folded) or not _is_word(folded[end]))
    )


def _without_citation_links(folded: str) -> str:
    """The text with each citation link blanked out, keeping its length so offsets still point into the text.

    A link counts as a citation when its label is the host it links to, or a parent of that host."""

    def blank(link: re.Match[str]) -> str:
        label = link.group(1).strip().split("/")[0].removeprefix("www.")
        host = _host(link.group(2)).removeprefix("www.")
        if host and (label == host or host.endswith(f".{label}")):
            return " " * len(link.group())
        return link.group()

    return _MARKDOWN_LINK.sub(blank, folded)


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


@frozen
class _HostSpan:
    """Where a link or a bare domain sits in the text, and the host it names."""

    start: int
    end: int
    host: str


def _urls(folded: str) -> list[_HostSpan]:
    spans = []
    for match in _URL.finditer(folded):
        # Sentence punctuation after a link is not part of it.
        end = match.end()
        while end > match.start() and folded[end - 1] in ".,;:!?":
            end -= 1
        if (host := _host(folded[match.start() : end])) and len(host) <= BRAND_DOMAIN_MAX_LENGTH:
            spans.append(_HostSpan(start=match.start(), end=end, host=host))
    return spans


def _bare_domains(folded: str, urls: list[_HostSpan]) -> list[_HostSpan]:
    return [
        _HostSpan(start=match.start(), end=match.end(), host=match.group())
        for match in _BARE_DOMAIN.finditer(folded)
        if not any(url.start <= match.start() < url.end for url in urls) and _DOMAIN_PARTS(match.group()).suffix
    ]


def check_brand_rows(
    check: AEOCitationCheck, matcher: BrandMatcher, matches: list[BrandMatch] | None = None
) -> list[AEOCheckBrand]:
    answer_length = len(check.answer_text or "")
    return [
        AEOCheckBrand(
            team_id=check.team_id,
            citation_check_id=check.id,
            brand_id=match.brand_id,
            created_at=check.created_at,
            mentioned=match.mentioned,
            cited=match.cited,
            retrieved=match.retrieved,
            first_position=match.first_position,
            answer_length=answer_length,
            citation_position=match.citation_position,
            matched_by=match.matched_by,
            mentions=[
                {"surface": mention.surface, "kind": mention.kind.value, "start": mention.start}
                for mention in match.mentions
            ],
        )
        for match in (matcher.match(check) if matches is None else matches)
    ]


def write_check_brands(
    checks: Sequence[AEOCitationCheck], matcher: BrandMatcher, *, brand_ids: set[uuid.UUID] | None = None
) -> int:
    """Write the brand rows of checks that are already saved, and return how many rows it wrote.

    The rows of these checks are replaced, so a repeated call writes the same rows. With `brand_ids`, only
    those brands' rows are replaced and the checks keep their other rows; without, every row is replaced
    and the checks are marked resolved. Either way each check's mention place is set from every brand the
    matcher finds, so it is current whichever brands the call rewrites."""
    if not checks:
        return 0
    # Every check of one call belongs to one team: a run and a backfill page are both per team.
    team_id = checks[0].team_id
    ids = [check.id for check in checks]
    existing = AEOCheckBrand.objects.for_team(team_id, canonical=True).filter(citation_check_id__in=ids)
    if brand_ids is not None:
        existing = existing.filter(brand_id__in=brand_ids)
    written = 0
    # One transaction, so a read never sees a check between losing its old rows and getting the new ones.
    with transaction.atomic():
        existing.delete()
        # In chunks, because a brand named by a common word gives every check of a page a row.
        for chunk_start in range(0, len(checks), WRITE_CHUNK_CHECKS):
            rows: list[AEOCheckBrand] = []
            moved: list[AEOCitationCheck] = []
            for check in checks[chunk_start : chunk_start + WRITE_CHUNK_CHECKS]:
                matches = matcher.match(check)
                rows += [
                    row
                    for row in check_brand_rows(check, matcher, matches)
                    if brand_ids is None or row.brand_id in brand_ids
                ]
                if (place := matcher.mention_place(matches)) != check.mention_place:
                    check.mention_place = place
                    moved.append(check)
            AEOCheckBrand.objects.for_team(team_id, canonical=True).bulk_create(rows, ignore_conflicts=True)
            if moved:
                AEOCitationCheck.objects.for_team(team_id, canonical=True).bulk_update(moved, ["mention_place"])
            written += len(rows)
        if brand_ids is None:
            AEOCitationCheck.objects.for_team(team_id, canonical=True).filter(id__in=ids).update(
                brands_resolved_at=timezone.now()
            )
    return written


_RESOLVE_FIELDS = (
    "id",
    "team_id",
    "run_id",
    "created_at",
    "check_failed",
    "answer_text",
    "cited_urls",
    "top_cited_domains",
    "retrieved_urls",
    "mention_place",
)


@frozen
class _ResumePoint:
    """The last check a pass resolved. Pages run from the newest check down, so the pass resumes below it."""

    created_at: dt.datetime
    id: uuid.UUID


@frozen
class _Page:
    """The checks of one page, and where the pass resumes once they are written. A page of a filtered pass
    may hold no checks: it then only moves the pass past a range that had none to read."""

    checks: list[AEOCitationCheck]
    resume: _ResumePoint


def _below(query: QuerySet[AEOCitationCheck], point: _ResumePoint | None) -> QuerySet[AEOCitationCheck]:
    if point is None:
        return query
    return query.filter(Q(created_at__lt=point.created_at) | Q(created_at=point.created_at, id__lt=point.id))


def _keyset_pages(query: QuerySet[AEOCitationCheck], after: _ResumePoint | None) -> Iterable[list[AEOCitationCheck]]:
    last = after
    while page := list(_below(query, last)[:RESOLVE_BATCH_SIZE]):
        last = _ResumePoint(created_at=page[-1].created_at, id=page[-1].id)
        yield page


def _pages(
    checks: QuerySet[AEOCitationCheck],
    *,
    after: _ResumePoint | None = None,
    select: Callable[[QuerySet[AEOCitationCheck]], QuerySet[AEOCitationCheck]] | None = None,
) -> Iterable[_Page]:
    """Keyset pages with a database limit: behind PgBouncer, iterator() would buffer the whole result.

    They follow (created_at, id) from the newest check down, which the team's window index serves. The
    oldest check comes last, so `has_unresolved_brands` stays true after a backfill that stopped early.

    With `select`, only the checks it keeps are read, `SCAN_BATCH_SIZE` checks of the history at a time,
    and the pass resumes below each range once it is read. Without that bound, one page query of a
    selective filter scans the rest of the history before it returns, and a time limit that stops it
    there leaves the pass nowhere to resume from."""
    ordered = checks.order_by("-created_at", "-id")
    query = (select(checks) if select else checks).only(*_RESOLVE_FIELDS).order_by("-created_at", "-id")
    if select is None:
        for page in _keyset_pages(query, after):
            yield _Page(checks=page, resume=_ResumePoint(created_at=page[-1].created_at, id=page[-1].id))
        return
    last = after
    while True:
        edge = list(_below(ordered, last).values_list("created_at", "id")[SCAN_BATCH_SIZE - 1 : SCAN_BATCH_SIZE])
        bound = _ResumePoint(created_at=edge[0][0], id=edge[0][1]) if edge else None
        in_range = _below(query, last)
        if bound is not None:
            in_range = in_range.filter(
                Q(created_at__gt=bound.created_at) | Q(created_at=bound.created_at, id__gte=bound.id)
            )
        for page in _keyset_pages(in_range, last):
            yield _Page(checks=page, resume=_ResumePoint(created_at=page[-1].created_at, id=page[-1].id))
        if bound is None:
            return
        yield _Page(checks=[], resume=bound)
        last = bound


# fold() lowercases the Kelvin sign to an ASCII k, which Postgres does not, so an answer holding one
# may name a brand that no case-insensitive match in SQL finds.
_FOLDS_TO_ASCII = "\u212a"
# Past this many names and domains the regex grows too large to compile or run well, so the pass reads
# every check, as it would without the prefilter.
MAX_PREFILTER_TERMS = 500


def _could_match(
    checks: QuerySet[AEOCitationCheck], identities: list[BrandIdentity], team_id: int
) -> QuerySet[AEOCitationCheck]:
    """The checks the matcher could find any of these brands in, or that have rows for them to remove.

    Every identifier the matcher looks for appears in the stored values as a case-insensitive substring:
    a name in the text, a domain in the text, the cited hosts or the retrieved URLs. So a substring
    match in SQL selects a superset of the checks the matcher matches, and a pass over a long history
    reads and matches only those. An identifier outside ASCII folds differently in Postgres, so it
    keeps every check."""
    terms = {term for identity in identities for term, _ in identity.terms}
    domains = {identity.domain for identity in identities}
    if len(terms | domains) > MAX_PREFILTER_TERMS or not all(value.isascii() for value in terms | domains):
        return checks
    # One case-insensitive regex per column reads each text once, where a LIKE per term reads it once a
    # term. re.escape only escapes punctuation, which a Postgres regex reads as the character itself.
    names = "|".join(re.escape(term) for term in sorted(terms | domains))
    hosts = "|".join(re.escape(domain) for domain in sorted(domains))
    rows = AEOCheckBrand.objects.for_team(team_id, canonical=True).filter(
        citation_check_id=OuterRef("pk"), brand_id__in=[identity.brand_id for identity in identities]
    )
    return checks.annotate(
        has_rows=Exists(rows),
        # Both lists of cited hosts: a host cited past the stored URLs is only in `top_cited_domains`.
        cited_text=Concat(Cast("cited_urls", TextField()), Cast("top_cited_domains", TextField())),
        retrieved_text=Cast("retrieved_urls", TextField()),
    ).filter(
        Q(has_rows=True)
        | Q(answer_text__contains=_FOLDS_TO_ASCII)
        | Q(cited_text__contains=_FOLDS_TO_ASCII)
        | Q(retrieved_text__contains=_FOLDS_TO_ASCII)
        | Q(answer_text__iregex=names)
        | Q(cited_text__iregex=hosts)
        | Q(retrieved_text__iregex=hosts)
    )


@frozen
class ResolveResult:
    checks: int
    brands: int
    rows: int


def resolve_unresolved_checks(team_id: int) -> ResolveResult:
    """Write every brand row of the checks that have none yet: the backfill of checks recorded before
    the rows existed, and of any write that failed after its check."""
    team_id = resolve_effective_team_id(team_id)
    matcher = BrandMatcher(catalog_identities(team_id))
    checks = AEOCitationCheck.objects.for_team(team_id, canonical=True).filter(brands_resolved_at__isnull=True)
    return _resolve(checks, matcher, brand_ids=None)


def resolve_run(team_id: int, run_id: str) -> ResolveResult:
    """Write every brand row of one run's checks again against the catalog of now. The runner wrote them
    against the catalog of the moment, which a brand edit or the brand sync may have changed since."""
    team_id = resolve_effective_team_id(team_id)
    matcher = BrandMatcher(catalog_identities(team_id))
    checks = AEOCitationCheck.objects.for_team(team_id, canonical=True).filter(run_id=run_id)
    return _resolve(checks, matcher, brand_ids=None)


def resolve_stale_brands(team_id: int) -> ResolveResult:
    """Resolve again, over the team's whole history, the brands whose name, aliases, domain, kind or
    status changed since their rows were written, the brands that never had any, and the brands whose
    names overlap those. Only those brands' rows are rewritten, and only the checks that could name, cite
    or have retrieved them are read. Those checks also get their mention place again.

    The pass saves its place after every page, so one that its task's time limit stops resumes there.
    A brand gets its new key only when its identity is still the one the pass matched, so an edit
    that lands during the pass leaves the brand stale, and the next pass starts it over."""
    team_id = resolve_effective_team_id(team_id)
    brands = AEOBrand.objects.for_team(team_id, canonical=True)
    catalog = [
        (brand, identity_of(brand))
        for brand in brands.only(
            *_IDENTITY_FIELDS,
            "mentions_key",
            "mentions_resolving_key",
            "mentions_resolved_before",
            "mentions_resolved_before_id",
        )
    ]
    stale = [(brand, identity) for brand, identity in catalog if identity.key != brand.mentions_key]
    if not stale:
        return ResolveResult(checks=0, brands=0, rows=0)
    stale += _stale_neighbours(team_id, catalog, stale)
    groups: dict[_ResumePoint | None, list[BrandIdentity]] = {}
    for brand, identity in stale:
        resume = None
        if brand.mentions_resolving_key != identity.key:
            # The brand counts as stale until a pass finishes: an edit back to the identity its rows had
            # before still finds them partly rewritten for the one this pass resolves.
            brands.filter(id=brand.id).update(
                mentions_key=None,
                mentions_resolving_key=identity.key,
                mentions_resolved_before=None,
                mentions_resolved_before_id=None,
            )
        elif brand.mentions_resolved_before and brand.mentions_resolved_before_id:
            resume = _ResumePoint(created_at=brand.mentions_resolved_before, id=brand.mentions_resolved_before_id)
        groups.setdefault(resume, []).append(identity)
    # Checks that were never resolved get every brand from `resolve_unresolved_checks`.
    resolved = AEOCitationCheck.objects.for_team(team_id, canonical=True).filter(brands_resolved_at__isnull=False)
    read = 0
    written = 0
    # The whole catalog matches, so a host goes to the brand on its most specific domain, as in a full pass:
    # news.ycombinator.com stays with its own brand when only ycombinator.com changed. Only the stale
    # brands' rows are written.
    matcher = BrandMatcher(identity for _, identity in catalog)
    for resume, identities in groups.items():
        # A brand that a newer pass took over or finished no longer resolves this pass's identity.
        resolving = reduce(
            operator.or_, (Q(id=identity.brand_id, mentions_resolving_key=identity.key) for identity in identities)
        )
        pages = _pages(
            resolved,
            after=resume,
            select=partial(_could_match, identities=identities, team_id=team_id),
        )
        for page in pages:
            # A pass that outlived its lock may run beside a newer one. Each page writes only the brands
            # still resolving this pass's identity, and locks them until it commits, so a newer pass takes
            # a brand over only between pages and its own writes land after this one's.
            with transaction.atomic():
                brand_ids = set(brands.filter(resolving).select_for_update().values_list("id", flat=True))
                if not brand_ids:
                    break
                if page.checks:
                    written += write_check_brands(page.checks, matcher, brand_ids=brand_ids)
                    request_run_stats(team_id, {check.run_id for check in page.checks})
                brands.filter(resolving).update(
                    mentions_resolved_before=page.resume.created_at, mentions_resolved_before_id=page.resume.id
                )
            read += len(page.checks)
        current = {brand.id: identity_of(brand).key for brand in brands.filter(resolving).only(*_IDENTITY_FIELDS)}
        for identity in identities:
            if current.get(identity.brand_id) == identity.key:
                brands.filter(id=identity.brand_id, mentions_resolving_key=identity.key).update(
                    mentions_key=identity.key,
                    mentions_resolving_key=None,
                    mentions_resolved_before=None,
                    mentions_resolved_before_id=None,
                )
    if read:
        bump_data_version_on_commit(team_id)
    return ResolveResult(checks=read, brands=len(stale), rows=written)


def _stale_neighbours(
    team_id: int, catalog: list[tuple[AEOBrand, BrandIdentity]], stale: list[tuple[AEOBrand, BrandIdentity]]
) -> list[tuple[AEOBrand, BrandIdentity]]:
    """The brands to resolve again because a stale brand that starts a pass for a new identity has a name
    that overlaps theirs: the longest name wins, so it can take their mentions. They are marked stale, so
    a pass that stops early still resolves them later."""
    starting = [identity for brand, identity in stale if brand.mentions_resolving_key != identity.key]
    stale_ids = {identity.brand_id for _, identity in stale}
    neighbours = overlapping_brands(
        starting, [identity for _, identity in catalog if identity.brand_id not in stale_ids]
    )
    if not neighbours:
        return []
    mark_brands_stale(team_id, neighbours)
    found = [(brand, identity) for brand, identity in catalog if brand.id in neighbours]
    for brand, _ in found:
        brand.mentions_resolving_key = None
    return found


def _term_words(identity: BrandIdentity) -> list[tuple[str, ...]]:
    return [words for term, _ in identity.terms if (words := tuple(_WORD.findall(term)))]


def _words_overlap(first: tuple[str, ...], second: tuple[str, ...]) -> bool:
    """Whether the two word sequences can cover the same words of a text: one holds the other, or one
    ends with the words the other starts with."""
    for offset in range(1 - len(second), len(first)):
        shared = range(max(0, offset), min(len(first), offset + len(second)))
        if all(first[index] == second[index - offset] for index in shared):
            return True
    return False


def overlapping_brands(changed: Iterable[BrandIdentity], catalog: Iterable[BrandIdentity]) -> set[uuid.UUID]:
    """The other brands of the catalog with a name that can overlap a name of a changed brand in a text.
    The matcher keeps only the longest of two overlapping names, so a change to one decides the other's
    mentions: adding "Google Analytics 4" takes mentions from Google."""
    by_word: dict[str, list[tuple[uuid.UUID, tuple[str, ...]]]] = {}
    for identity in catalog:
        for words in _term_words(identity):
            for word in set(words):
                by_word.setdefault(word, []).append((identity.brand_id, words))
    found: set[uuid.UUID] = set()
    for identity in changed:
        for words in _term_words(identity):
            for word in set(words):
                for brand_id, other in by_word.get(word, ()):
                    if brand_id != identity.brand_id and brand_id not in found and _words_overlap(words, other):
                        found.add(brand_id)
    return found


def mark_brands_stale(team_id: int, brand_ids: Iterable[uuid.UUID]) -> None:
    """Make the next pass resolve these brands' whole history again, from the start."""
    AEOBrand.objects.for_team(team_id, canonical=True).filter(id__in=list(brand_ids)).update(
        mentions_key=None, mentions_resolving_key=None, mentions_resolved_before=None, mentions_resolved_before_id=None
    )


def _resolve(
    checks: QuerySet[AEOCitationCheck], matcher: BrandMatcher, *, brand_ids: set[uuid.UUID] | None
) -> ResolveResult:
    read = 0
    written = 0
    team_id = None
    for page in _pages(checks):
        team_id = page.checks[0].team_id
        with transaction.atomic():
            written += write_check_brands(page.checks, matcher, brand_ids=brand_ids)
            request_run_stats(team_id, {check.run_id for check in page.checks})
        read += len(page.checks)
    if team_id is not None:
        bump_data_version_on_commit(team_id)
    return ResolveResult(checks=read, brands=len(matcher.brand_ids), rows=written)


def teams_with_checks() -> list[int]:
    return list(AEOCitationCheck.objects.unscoped().values_list("team_id", flat=True).distinct())


def has_unresolved_checks(team_id: int) -> bool:
    """Whether any check waits for its brand rows: one recorded before the rows existed, or one whose
    rows the runner failed to write. `aeo_check_unresolved_idx` holds only those checks."""
    return (
        AEOCitationCheck.objects.for_team(resolve_effective_team_id(team_id), canonical=True)
        .filter(brands_resolved_at__isnull=True)
        .exists()
    )


def enrich_lock(team_id: int, *, timeout: int) -> Lock:
    """The team's lock for bringing brand rows up to date. The task and the backfill command both take it,
    so two passes never interleave their writes and leave a brand marked current over older rows."""
    return get_client().lock(f"aeo_check_brands_enrich:{team_id}", timeout=timeout)


def has_stale_brands(team_id: int) -> bool:
    """Whether a brand waits for the pass over its history."""
    brands = AEOBrand.objects.for_team(resolve_effective_team_id(team_id), canonical=True).only(
        *_IDENTITY_FIELDS, "mentions_key"
    )
    return any(identity_of(brand).key != brand.mentions_key for brand in brands)


@frozen
class EnrichResult:
    brands_added: int
    stale: ResolveResult
    unresolved: ResolveResult
    run: ResolveResult | None


def enrich_check_brands(team_id: int, *, run_id: str | None = None) -> EnrichResult:
    """Bring the team's brand rows up to date: resolve the brands that changed over the history, then the
    checks that have no rows, then the given run's checks again.

    Before a backfill, every domain a stored answer cited gets a catalog row, so each cited brand has an
    entity to resolve to. The rows are replaced, never added to, so a repeated call writes the same rows."""
    team_id = resolve_effective_team_id(team_id)
    added = 0
    if has_unresolved_checks(team_id):
        # The catalog sync reads the citation rows, so checks recorded before those existed get them first.
        if has_checks_without_facts(team_id):
            backfill_facts(team_id)
        added = sync_brands_from_citations(team_id).created
    stale = resolve_stale_brands(team_id)
    unresolved = resolve_unresolved_checks(team_id)
    run = resolve_run(team_id, run_id) if run_id else None
    return EnrichResult(brands_added=added, stale=stale, unresolved=unresolved, run=run)
