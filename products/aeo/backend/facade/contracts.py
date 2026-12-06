"""Boundary contracts for the AEO product.

The only data shapes other modules may consume. Never expose ORM instances.
"""

from __future__ import annotations

import datetime as dt

from posthog.dataclasses import frozen
from posthog.enums import LabeledStrEnum


@frozen
class CitationRunSummary:
    """Outcome of one citation-check run across the team's prompt set."""

    team_id: int
    run_id: str | None
    prompts: int
    engines: tuple[str, ...]
    checks: int
    engine_failures: int
    cited: int
    rows_written: int
    write_failures: int
    error: str | None = None
    # Answered prompts dropped because a later run had already recorded them.
    superseded: int = 0


@frozen
class EngineAnswer:
    engine: str
    answer_text: str
    checked_at: dt.datetime


@frozen
class CitationGap:
    prompt_id: str
    # Hash of the prompt's first version: stays the same when the text is edited, so it can key the gap.
    prompt_hash: str
    prompt_text: str
    checks: int
    cited_checks: int
    mentioned_checks: int
    engines: tuple[str, ...]
    engines_not_citing: tuple[str, ...]
    competitor_urls: tuple[str, ...]
    competitor_domains: tuple[str, ...]
    engine_search_queries: tuple[str, ...]
    our_cited_urls: tuple[str, ...]
    latest_answers: tuple[EngineAnswer, ...]
    last_checked_at: dt.datetime

    @property
    def citation_rate(self) -> float:
        return self.cited_checks / self.checks if self.checks else 0.0


class CheckMode(LabeledStrEnum):
    """How an engine answered: with its web search tool, or from its training data alone."""

    WEB_SEARCH = "web_search", "Web search"
    NO_SEARCH = "no_search", "No search"


class CheckFrequency(LabeledStrEnum):
    DAILY = "daily", "Daily"
    EVERY_3_DAYS = "every_3_days", "Every 72 hours"
    WEEKLY = "weekly", "Weekly"


AEO_CITATION_TRACKING_FLAG = "aeo-citation-tracking"
AI_VISIBILITY_ACCESS_FLAG = "web-analytics-content-autopilot"
DEFAULT_MAX_ACTIVE_PROMPTS = 100
# A list page holds up to 100 checks, and an answer can run to tens of thousands of characters, so lists
# carry this much of each answer, stored when the check is written.
ANSWER_SNIPPET_CHARS = 300
PROMPT_LIMIT_ERROR_CODE = "prompt_limit_reached"

OUT_OF_AI_CREDITS_MESSAGE = (
    "Your organization reached its AI credit usage limit. "
    "Increase the limits in Billing settings, or ask an org admin to do so."
)
PROMPT_TOPIC_MAX_LENGTH = 200
MAX_TOPIC_PROMPT_IDS = 500
PROMPT_VERSION_DESCRIPTION_MAX_LENGTH = 400
MAX_RANKED_COMPETITORS = 10
MAX_RANKED_DOMAINS = 20
MAX_RANKED_PAGES = 20
MAX_MOVERS = 5
# One answer in a window would read as a rate of 0 or 100%, so a mover needs a few answers in each.
MIN_MOVER_ANSWERS = 3


class BrandedSegment(LabeledStrEnum):
    """Which checks a set-level read counts, by whether the prompt as it ran names the brand."""

    ALL = "all", "All"
    BRANDED = "branded", "Branded"
    NON_BRANDED = "non_branded", "Non-branded"


@frozen
class PromptEngineCheck:
    """The most recent check of one prompt against one answer engine. A no-search engine never cites,
    so `mentioned` is the column to read for it."""

    engine: str
    mode: CheckMode
    cited: bool
    mentioned: bool
    check_failed: bool
    target_best_position: int | None
    search_queries: tuple[str, ...]
    checked_at: dt.datetime


class PromptCoverage(LabeledStrEnum):
    """Prompts by who their answers in a window named: the own brand, a tracked competitor, both or neither."""

    COMPETITORS_ONLY = "competitors_only", "Competitors only"
    OWN_NAMED = "own_named", "Own named"
    SHARED = "shared", "Shared"
    OWN_ONLY = "own_only", "Own only"
    NEITHER = "neither", "Neither"


@frozen
class PromptBrandMention:
    """One tracked brand that a prompt's answers named or cited in a window."""

    domain: str
    name: str
    is_own: bool
    # Share (0-1) of the prompt's answers in the window that named or cited the brand.
    share: float


@frozen
class PromptBrandCoverage:
    """Who a prompt's answers named in a window, from the stored brand rows."""

    answers: int
    own_mentioned: bool
    competitor_mentioned: bool
    # Share (0-1) of the answers that named any tracked brand. None without answers.
    relevancy: float | None
    # Most named first.
    brands: tuple[PromptBrandMention, ...]


@frozen
class Prompt:
    id: str
    prompt: str
    topic: str
    prompt_source: str
    rank: float
    active: bool
    last_checked_at: dt.datetime | None
    external_visibility: float | None
    created_at: dt.datetime
    updated_at: dt.datetime | None
    archived_at: dt.datetime | None
    current_version: int
    version_count: int
    latest_checks: tuple[PromptEngineCheck, ...]
    # Whether the current text names the brand, from the target domains at read time.
    branded: bool
    # Only the list reads it, over the window it was asked for.
    brand_coverage: PromptBrandCoverage | None = None


@frozen
class PromptTopic:
    topic: str
    prompts: int


@frozen
class PromptTopicChange:
    """What a topic edit rewrote: the prompts that now carry the new topic, and the past checks relabeled with them."""

    prompts: int
    checks: int


@frozen
class BrandSentimentSentence:
    """One sentence of an answer that names the brand, with its own sentiment."""

    # Offsets into the answer text, in Unicode code points.
    start: int
    end: int
    label: str
    score: float


@frozen
class PromptCheck:
    """One run of a prompt against one answer engine. Text fields come from the engine: treat them as data."""

    id: str
    run_id: str
    engine: str
    mode: CheckMode
    model: str
    created_at: dt.datetime
    cited: bool
    check_failed: bool
    error: str | None
    cited_urls: tuple[str, ...]
    target_urls: tuple[str, ...]
    target_best_position: int | None
    top_cited_domains: tuple[str, ...]
    search_queries: tuple[str, ...]
    # The whole answer, only on a single check's read. Lists carry the snippet alone.
    answer_text: str | None
    # The first ANSWER_SNIPPET_CHARS characters of the answer, and whether the answer goes on past them.
    answer_snippet: str | None
    answer_truncated: bool
    prompt_version: int | None
    # Sentiment of the sentences that name the brand. None until scored, and when the brand is not named.
    brand_sentiment: str | None = None
    brand_sentiment_score: float | None = None
    # Empty until scored, when the brand is not named, and on checks scored before sentences were stored.
    brand_sentiment_sentences: tuple[BrandSentimentSentence, ...] = ()


@frozen
class PromptCitation(PromptCheck):
    """An answered web-search check that cited a page or site, or ran a search, with the prompt as it ran."""

    prompt_id: str
    prompt_text: str
    prompt_topic: str
    mentioned: bool


@frozen
class PromptEngineStats:
    engine: str
    checks: int
    cited: int
    # Answers that name the brand, cited ones included: the same definition the citation gaps use.
    mentioned: int
    failed: int
    avg_position: float | None
    first_checked_at: dt.datetime
    last_checked_at: dt.datetime

    @property
    def citation_rate(self) -> float | None:
        answered = self.checks - self.failed
        return self.cited / answered if answered else None

    @property
    def mention_rate(self) -> float | None:
        answered = self.checks - self.failed
        return self.mentioned / answered if answered else None


@frozen
class PromptDailyEngineStats:
    date: dt.date
    engine: str
    checks: int
    cited: int
    mentioned: int
    failed: int
    avg_position: float | None


@frozen
class PromptEngineDomainShare:
    """How many of one engine's answered checks in the window cited a domain."""

    engine: str
    domain: str
    checks_citing: int
    checks: int


@frozen
class PromptEngineSentiment:
    """Brand sentiment of one engine's answered checks in the window. `unscored` answers name the
    brand but have no sentiment yet."""

    engine: str
    positive: int
    neutral: int
    negative: int
    unscored: int


@frozen
class PromptSearchWord:
    word: str
    count: int


@frozen
class PromptStats:
    total_checks: int
    # The names an answer must contain to count as a mention, so a client can filter answers the same way.
    brand_names: tuple[str, ...]
    engines: tuple[PromptEngineStats, ...]
    daily_from: dt.date
    daily_to: dt.date
    daily: tuple[PromptDailyEngineStats, ...]
    consensus: tuple[PromptEngineDomainShare, ...]
    sentiment: tuple[PromptEngineSentiment, ...]
    top_words: tuple[PromptSearchWord, ...]


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


@frozen
class PromptSetCounts:
    """Web-search checks across the prompt set in one window, all engines. Rates leave failed checks out."""

    checks: int
    failed: int
    cited: int
    mentioned: int
    # Distinct prompts that ran at least once in the window, and how many of them were cited at least once.
    prompts: int
    prompts_cited: int
    avg_position: float | None

    @property
    def citation_rate(self) -> float | None:
        return _rate(self.cited, self.checks - self.failed)

    @property
    def mention_rate(self) -> float | None:
        return _rate(self.mentioned, self.checks - self.failed)


@frozen
class PromptSetEngineCounts(PromptSetCounts):
    engine: str


@frozen
class PromptSetTopicCounts(PromptSetCounts):
    """Checks that ran with this topic in the window, and the active prompts that have it now."""

    topic: str
    active_prompts: int


@frozen
class PromptSetEngineTopicCounts:
    """Answered checks of one engine that ran with one topic in the window. A pair with no answer has no row."""

    engine: str
    topic: str
    answers: int
    mentioned: int

    @property
    def mention_rate(self) -> float:
        return self.mentioned / self.answers


@frozen
class PromptSetDomain:
    """How many answers across the set cited a domain in the window."""

    domain: str
    answers: int
    share_of_answers: float
    is_target: bool


@frozen
class PromptSetSearchPrompt:
    """A prompt whose answers ran a search, with its current text."""

    id: str
    text: str


@frozen
class PromptSetSearch:
    """A web search the engines ran while answering, across the set in the window."""

    query: str
    prompts: int
    answers: int
    cited: int
    engines: tuple[str, ...]
    top_prompts: tuple[PromptSetSearchPrompt, ...]


# The length of each list in a search detail.
MAX_DETAIL_DOMAINS = 10
MAX_RELATED_SEARCHES = 8
MAX_DETAIL_PROMPTS = 10


@frozen
class PromptSetRelatedSearch:
    """Another search the engines ran in the same answers as the search a detail is for."""

    query: str
    answers: int
    share_of_answers: float


@frozen
class PromptSetSearchDetail:
    """What the answers that ran one web search in the window cited, searched for next to it, and came from.

    The fact rows tie a citation to the answer, not to one of its searches, so `domains` counts the sites
    those answers cited, whichever of their searches surfaced them."""

    query: str
    window_from: dt.date
    window_to: dt.date
    answers: int
    prompts: int
    cited: int
    engines: tuple[str, ...]
    domains_cited: int
    # Place of the best-ranked own domain among every cited domain, from 1. None when no answer cited one.
    target_rank: int | None
    domains: tuple[PromptSetDomain, ...]
    related_searches: tuple[PromptSetRelatedSearch, ...]
    keywords: tuple[str, ...]
    top_prompts: tuple[PromptSetSearchPrompt, ...]


# The length of each list in a brand detail.
MAX_BRAND_PROMPTS = 100
MAX_BRAND_SITES = 20
MAX_BRAND_SITE_PAGES = 10
MAX_BRAND_SEARCHES = 20
# Example sentences per sentiment label.
MAX_BRAND_SENTIMENT_EXAMPLES = 2


class CitedSiteRelation(LabeledStrEnum):
    """Whose site a domain cited next to a brand is, from the brand's side."""

    OWNED = "owned", "Owned"
    COMPETITOR = "competitor", "Competitor"
    OTHER = "other", "Other"


@frozen
class BrandRates:
    """How the answers in one stretch of days treated a brand. A rate is None when it has no base."""

    answers: int
    answers_mentioning: int
    visibility: float | None
    citation_rate: float | None
    # Mean of the brand's best place among the sources of the answers that cite it, from 1.
    average_position: float | None
    positive_share: float | None


@frozen
class BrandPrompt:
    """A prompt whose answers name or cite the brand."""

    id: str
    text: str
    topic: str | None
    answers: int
    answers_mentioning: int
    mention_rate: float
    engines: tuple[str, ...]


@frozen
class BrandCitedPage:
    """A page the answers naming a brand cited, without its tracking parameters."""

    url: str
    answers: int
    share_of_answers: float


@frozen
class BrandCitedSite:
    """A registrable domain the answers naming a brand cited, with its pages cited most."""

    domain: str
    answers: int
    share_of_answers: float
    relation: CitedSiteRelation
    pages: tuple[BrandCitedPage, ...]


@frozen
class BrandSentimentExample:
    """One sentence of an answer that names the brand, with the sentiment it was scored."""

    sentence: str
    sentiment: str
    engine: str
    prompt_id: str


@frozen
class BrandSentiment:
    """How the scored answers naming a brand speak about it. Shares are None while no answer is scored."""

    scored: int
    positive_share: float | None
    neutral_share: float | None
    negative_share: float | None
    examples: tuple[BrandSentimentExample, ...]


@frozen
class BrandSearch:
    """A web search the engines ran in answers that name the brand."""

    query: str
    answers: int
    share_of_answers: float
    prompts: int
    engines: tuple[str, ...]


@frozen
class BrandDetail:
    """What the answers from `window_from` to `window_to` say about one brand of the catalog.

    The project's own brands count as one, as on the rankings, so `domains` lists every own domain."""

    brand: Brand
    domains: tuple[str, ...]
    window_from: dt.date
    window_to: dt.date
    days: int
    branded: BrandedSegment
    engine: str | None
    topic: str | None
    current: BrandRates
    # The `days` days before, or None when they have too few answers to compare with.
    previous: BrandRates | None
    # The last day of the window with answers, and its rates.
    latest_date: dt.date | None
    latest: BrandRates | None
    days_with_answers: int
    prompts: tuple[BrandPrompt, ...]
    cited_sites: tuple[BrandCitedSite, ...]
    sentiment: BrandSentiment
    searches: tuple[BrandSearch, ...]


@frozen
class PromptSetOverview:
    """How the whole prompt set did from `window_from` to `window_to`, against the `days` days before."""

    days: int
    window_from: dt.date
    window_to: dt.date
    # Active, unarchived prompts: the ones the next daily run takes.
    prompts_tracked: int
    target_domains: tuple[str, ...]
    brand_names: tuple[str, ...]
    branded: BrandedSegment
    engine: str | None
    topic: str | None
    current: PromptSetCounts
    previous: PromptSetCounts
    # Answered checks in the current window on each side of the split, whatever `branded` selects.
    branded_answers: int
    non_branded_answers: int
    engines: tuple[PromptSetEngineCounts, ...]
    daily: tuple[PromptDailyEngineStats, ...]
    topics: tuple[PromptSetTopicCounts, ...]
    engine_topics: tuple[PromptSetEngineTopicCounts, ...]
    top_domains: tuple[PromptSetDomain, ...]
    top_searches: tuple[PromptSetSearch, ...]
    avg_mention_place: float | None
    tracked_competitors: int


class PromptOrigin(LabeledStrEnum):
    API = "api"
    SUGGESTION = "suggestion"


@frozen
class PromptImport:
    prompt: str
    topic: str = ""
    external_visibility: float | None = None
    origin: PromptOrigin = PromptOrigin.API


@frozen
class PromptImportResult:
    created: int
    updated: int
    skipped: int


@frozen
class PromptUpdate:
    """A partial edit of one prompt. None leaves the field as it is."""

    active: bool | None = None
    topic: str | None = None
    prompt: str | None = None
    version_description: str | None = None
    current_version: int | None = None
    archived: bool | None = None


@frozen
class PromptAuthor:
    email: str
    name: str


@frozen
class PromptVersion:
    version: int
    text: str
    version_description: str
    created_by: PromptAuthor | None
    created_at: dt.datetime
    is_current: bool


class PromptNotFoundError(Exception):
    pass


class PromptCheckNotFoundError(Exception):
    pass


@frozen
class PromptLimit:
    max_active_prompts: int
    active_prompts: int

    @property
    def remaining(self) -> int:
        return max(0, self.max_active_prompts - self.active_prompts)


class PromptLimitError(Exception):
    def __init__(self, limit: PromptLimit, adding: int) -> None:
        if limit.remaining == 0:
            message = (
                f"You're tracking {limit.active_prompts} prompts, and this project can track up to "
                f"{limit.max_active_prompts}. Turn off some prompts first."
            )
        else:
            message = (
                f"This would turn on {adding} prompts, but only {limit.remaining} more fit in this project's limit "
                f"of {limit.max_active_prompts} tracked prompts. Turn off some prompts first."
            )
        super().__init__(message)


BRAND_NAME_MAX_LENGTH = 200


def is_findable_brand_name(name: str) -> bool:
    """Whether answers are searched for this brand name or alias. One character, or a name without a letter
    or digit, occurs in almost every answer, so it would match everywhere."""
    name = name.strip()
    return len(name) > 1 and any(char.isalnum() for char in name)


KEYWORD_MAX_LENGTH = 100
MAX_KEYWORDS_PER_TEAM = 200
BRAND_DOMAIN_MAX_LENGTH = 253
COMPETITOR_CANDIDATE_DAYS = 7


class BrandKind(LabeledStrEnum):
    OWN = "own", "Own"
    COMPETITOR = "competitor", "Competitor"
    PUBLISHER = "publisher", "Publisher"
    UNKNOWN = "unknown", "Unknown"


class BrandStatus(LabeledStrEnum):
    SUGGESTED = "suggested", "Suggested"
    CONFIRMED = "confirmed", "Confirmed"
    IGNORED = "ignored", "Ignored"


class BrandSource(LabeledStrEnum):
    CITATIONS = "citations", "Citations"
    MANUAL = "manual", "Manual"


class MentionKind(LabeledStrEnum):
    """Which identifier of a brand an answer used. The first four are found in the answer text."""

    NAME = "name", "Name"
    ALIAS = "alias", "Alias"
    DOMAIN_LABEL = "domain_label", "Domain label"
    DOMAIN = "domain", "Domain"
    URL = "url", "URL"
    # Not in the text: the answer cites, or the engine retrieved, a page on the brand's domain.
    CITATION = "citation", "Citation"
    RETRIEVAL = "retrieval", "Retrieval"


@frozen
class Brand:
    """One company in the team's brand catalog, keyed by its registrable domain."""

    id: str
    name: str
    domain: str
    kind: BrandKind
    status: BrandStatus
    source: BrandSource
    aliases: tuple[str, ...]
    created_at: dt.datetime
    updated_at: dt.datetime | None


@frozen
class CompetitorCandidate:
    """A suggested brand that answers to non-branded prompts both name and cite, so likely a competitor."""

    brand_id: str
    name: str
    domain: str
    answers_naming: int
    answers_citing: int


@frozen
class BrandUpdate:
    """A partial edit of one brand. None leaves the field as it is."""

    name: str | None = None
    kind: BrandKind | None = None
    status: BrandStatus | None = None
    aliases: tuple[str, ...] | None = None


@frozen
class BrandCreate:
    """A brand a person adds to the catalog. `domain` may be a URL or a host; it is stored as its registrable domain."""

    domain: str
    kind: BrandKind
    name: str | None = None
    aliases: tuple[str, ...] = ()


@frozen
class BrandSyncResult:
    domains: int
    created: int


class BrandNotFoundError(Exception):
    pass


# "-90d" counts today too, so the longest relative range has 91 days.
MAX_WINDOW_DAYS = 91
# The window the page opens on, and so the one the stored results are kept ready for.
DEFAULT_DATE_FROM = "-30d"
KEYWORD_DEFAULT_DATE_FROM = "-7d"


class InvalidDateRangeError(Exception):
    """`date_from` or `date_to` cannot be read, or the range is too long. The message is safe to show the user."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


class CoverageReadRefused(Exception):
    """A prompt coverage read can't start yet. `unavailable` is set when the limits can't be checked at all."""

    def __init__(self, retry_after: int, *, unavailable: bool = False) -> None:
        super().__init__(retry_after)
        self.retry_after = retry_after
        self.unavailable = unavailable


class BrandCreateError(Exception):
    """The brand cannot be added. The message is safe to show the user."""


@frozen
class EngineSetting:
    """One engine as the project runs it. `available` is false when the deployment cannot run the engine,
    for example without the API key it needs, and then it never runs whatever `enabled` says."""

    engine: str
    mode: CheckMode
    available: bool
    enabled: bool
    frequency: CheckFrequency


@frozen
class LastRun:
    """When the project's latest finished run ended. None before any run has ended."""

    ended_at: dt.datetime | None


@frozen
class EngineSettingUpdate:
    """A partial edit of one engine's setting. None leaves the field as it is."""

    enabled: bool | None = None
    frequency: CheckFrequency | None = None


class EngineNotFoundError(Exception):
    pass


class PromptUpdateError(Exception):
    """The edit is not allowed in the prompt's current state. The message is safe to show the user."""


class PromptTextConflictError(Exception):
    """The new text matches another prompt in the set. The message is safe to show the user."""


class PromptTopicNotFoundError(Exception):
    """No prompt in the set has the topic. The message is safe to show the user."""


class PromptTopicError(Exception):
    """The topic edit is not valid. The message is safe to show the user."""


class PromptTopicConflictError(Exception):
    """The new topic name is taken by another topic. The message is safe to show the user."""


class OutOfAICreditsError(Exception):
    pass


class PromptSuggestionError(Exception):
    """Prompt suggestions could not be produced. The message is safe to show the user."""


class PromptCircle(LabeledStrEnum):
    """Where a prompt sits between the buyer, the brand and its competitors."""

    DIFFERENTIATION = "differentiation"
    BATTLEGROUND = "battleground"
    VULNERABILITY = "vulnerability"
    TABLE_STAKES = "table_stakes"
    BRANDED = "branded"


class FunnelStage(LabeledStrEnum):
    TOP = "top"
    MIDDLE = "middle"
    BOTTOM = "bottom"


@frozen
class PromptSuggestionRequest:
    domain: str
    brand: str = ""
    description: str = ""
    competitors: tuple[str, ...] = ()
    topics: tuple[str, ...] = ()
    count: int = 20


@frozen
class PromptSuggestion:
    prompt: str
    topic: str
    circle: PromptCircle
    funnel_stage: FunnelStage
    branded: bool
    reason: str


class SuggestionJobStatus(LabeledStrEnum):
    """The state of a prompt or keyword suggestion job."""

    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


MAX_SUGGESTED_COMPETITORS = 5


@frozen
class SuggestedCompetitor:
    """A competitor the model named while it researched the site. `domain` is empty when a person gave only a name
    and the model did not find its site."""

    name: str
    domain: str


@frozen
class PromptSuggestionJob:
    id: str
    status: SuggestionJobStatus
    suggestions: tuple[PromptSuggestion, ...] = ()
    competitors: tuple[SuggestedCompetitor, ...] = ()
    error: str = ""


class PromptSuggestionJobNotFoundError(Exception):
    pass


@frozen
class HeadToHeadTopic:
    """The shared answers of one topic: answers whose text names both the project and one competitor."""

    topic: str
    shared_answers: int
    own_first: int
    own_first_share: float
    own_average_place: float
    rival_average_place: float


@frozen
class HeadToHead:
    """Of the answers whose text names both the project and one competitor, how many name the project first."""

    shared_answers: int
    own_first: int
    own_first_share: float
    topics: tuple[HeadToHeadTopic, ...]


@frozen
class HeadToHeadPrompt:
    """One prompt's shared answers with one competitor."""

    prompt_id: str
    prompt: str
    shared_answers: int
    own_first: int
    own_first_share: float


@frozen
class PromptSetHeadToHeadPrompts:
    """The prompts behind one topic of one competitor's head-to-head, from `window_from` to `window_to`."""

    days: int
    window_from: dt.date
    window_to: dt.date
    branded: BrandedSegment
    engine: str | None
    topic: str
    domain: str
    name: str
    prompts: tuple[HeadToHeadPrompt, ...]


@frozen
class RankedBrand:
    """How often answers named one brand: the project's own, or a competitor derived from the
    domains the engines cite."""

    domain: str
    name: str
    is_target: bool
    # The catalog brand the row stands for: for the target, the first own brand. Opens its brand detail.
    brand_id: str | None
    answers_mentioning: int
    visibility: float | None
    previous_visibility: float | None
    # Shares of the scored answers naming the brand, on the one base `sentiment_scored`. Each is None when it is 0.
    sentiment_scored: int
    positive_share: float | None
    neutral_share: float | None
    negative_share: float | None
    # None for the project's own brand, and for a competitor no answer names next to it.
    head_to_head: HeadToHead | None


@frozen
class RankedBrandDay:
    """One brand's visibility on one day."""

    date: dt.date
    domain: str
    answers: int
    visibility: float | None


@frozen
class RankedDomain:
    """A registrable domain the engines cited, with how many answers and distinct pages."""

    domain: str
    answers: int
    share_of_answers: float
    urls: int
    is_target: bool
    is_competitor: bool


@frozen
class RankedPage:
    """A page the engines cited."""

    url: str
    answers: int
    share_of_answers: float
    is_target: bool


@frozen
class RankedTopicBrand:
    """One brand's visibility and mention order in the answers to one topic's prompts."""

    topic: str
    domain: str
    answers: int
    answers_mentioning: int
    visibility: float | None
    # Answers whose text names the brand: the base of `average_place`. An answer that only cites it has no place.
    answers_placed: int
    average_place: float | None


@frozen
class TopicBrandPrompt:
    """One prompt of a topic, with the project's visibility and mention order next to one brand's."""

    prompt_id: str
    prompt: str
    answers: int
    target_answers_mentioning: int
    target_visibility: float | None
    target_average_place: float | None
    brand_answers_mentioning: int
    brand_visibility: float | None
    brand_average_place: float | None


@frozen
class PromptSetTopicBrandPrompts:
    """The prompts of one topic, comparing the project with one ranked brand, from `window_from` to `window_to`."""

    days: int
    window_from: dt.date
    window_to: dt.date
    branded: BrandedSegment
    engine: str | None
    topic: str
    domain: str
    name: str
    is_target: bool
    prompts: tuple[TopicBrandPrompt, ...]


@frozen
class PromptSetRankings:
    """Brand visibility against competitors, and the domains and pages the engines cite, from
    `window_from` to `window_to`."""

    days: int
    window_from: dt.date
    window_to: dt.date
    branded: BrandedSegment
    engine: str | None
    topic: str | None
    answers: int
    competitors_confirmed: bool
    brands: tuple[RankedBrand, ...]
    daily: tuple[RankedBrandDay, ...]
    top_domains: tuple[RankedDomain, ...]
    top_pages: tuple[RankedPage, ...]
    topic_brands: tuple[RankedTopicBrand, ...]


@frozen
class PromptMover:
    """A prompt whose mention rate changed between the current window and the window before."""

    prompt_id: str
    prompt: str
    topic: str
    answers: int
    mentioned: int
    mention_rate: float
    previous_answers: int
    previous_mentioned: int
    previous_mention_rate: float
    change: float


@frozen
class PageMover:
    """A page on an own domain whose citation rate changed between the current window and the window before."""

    url: str
    answers_citing: int
    citation_rate: float
    previous_answers_citing: int
    previous_citation_rate: float
    change: float


@frozen
class PromptSetMovers:
    """The prompts and own pages that gained and lost the most between `window_from` to `window_to` and
    the `days` days before."""

    days: int
    window_from: dt.date
    window_to: dt.date
    branded: BrandedSegment
    engine: str | None
    topic: str | None
    answers: int
    previous_answers: int
    min_answers: int
    prompt_gainers: tuple[PromptMover, ...]
    prompt_losers: tuple[PromptMover, ...]
    page_gainers: tuple[PageMover, ...]
    page_losers: tuple[PageMover, ...]


MAX_KEYWORD_MODIFIERS = 50
MAX_MODIFIER_EXAMPLES = 3


@frozen
class Keyword:
    id: str
    keyword: str
    created_at: dt.datetime


@frozen
class KeywordCreateResult:
    created: int
    skipped: int


class KeywordNotFoundError(Exception):
    pass


class KeywordLimitError(Exception):
    """The request would take the project past its keyword cap. The message is safe to show the user."""


MAX_SUGGESTED_KEYWORDS = 50
# Suggestions count engine searches over the most recent checks of this window, which bounds the read.
KEYWORD_SUGGESTION_SEARCH_DAYS = 30
KEYWORD_SUGGESTION_SEARCH_CHECKS = 2000


class KeywordSuggestionError(Exception):
    """Keyword suggestions could not be produced. The message is safe to show the user."""


@frozen
class KeywordSuggestionRequest:
    domain: str
    brand: str = ""
    description: str = ""
    count: int = 20


@frozen
class KeywordSuggestion:
    keyword: str
    reason: str
    # Recent answers whose web searches contain the keyword, counted by PostHog rather than the model.
    searched_checks: int


@frozen
class KeywordSuggestionJob:
    id: str
    status: SuggestionJobStatus
    suggestions: tuple[KeywordSuggestion, ...] = ()
    error: str = ""


class KeywordSuggestionJobNotFoundError(Exception):
    pass


@frozen
class KeywordReportRow:
    """How one keyword shows up across the answered checks in the window. Each rate is None when its
    denominator is zero."""

    keyword: str
    prompts: int
    prompt_checks: int
    prompt_mention_rate: float | None
    prompt_cited_rate: float | None
    searched_checks: int
    searched_rate: float | None
    searched_cited_rate: float | None
    answer_checks: int
    answer_rate: float | None
    uses_per_answer: float | None
    answer_mention_rate: float | None
    avg_citation_position: float | None
    median_first_mention_depth: float | None


@frozen
class KeywordReport:
    days: int
    window_from: dt.date
    window_to: dt.date
    answers: int
    brand_names: tuple[str, ...]
    keywords: tuple[KeywordReportRow, ...]


class ModifierKind(LabeledStrEnum):
    FRESHNESS = "freshness", "Freshness"
    PRICING = "pricing", "Pricing"
    COMPARISON = "comparison", "Comparison"
    DOCS = "docs", "Docs"
    SITE = "site", "Site"
    COMPETITOR = "competitor", "Competitor"
    OTHER = "other", "Other"


@frozen
class ModifierEngineCount:
    engine: str
    answers: int


@frozen
class KeywordModifier:
    """A word or two-word phrase the engines searched for that the prompt did not contain."""

    term: str
    kind: ModifierKind
    answers: int
    share: float
    cited_rate: float | None
    engines: tuple[ModifierEngineCount, ...]
    example_searches: tuple[str, ...]


@frozen
class KeywordModifierReport:
    days: int
    window_from: dt.date
    window_to: dt.date
    keyword: str | None
    answers: int
    baseline_cited_rate: float | None
    modifiers: tuple[KeywordModifier, ...]


@frozen
class VisibilityDashboard:
    """A dashboard created for the team's AI visibility."""

    id: int
    name: str


SETUP_PROMPT_COUNT = 20
SETUP_KEYWORD_COUNT = 20
# A project that already has this many active prompts or keywords keeps its own list, and setup skips the step.
SETUP_ENOUGH_PROMPTS = 10
SETUP_PROMPT_COUNT_MAX = 50
SETUP_ENOUGH_KEYWORDS = 10
SETUP_WEBSITE_DAYS = 7
MAX_SETUP_WEBSITES = 5


class WebsiteSource(LabeledStrEnum):
    """Where PostHog found a website the project may be about."""

    OWN_BRAND = "own_brand"
    APP_URLS = "app_urls"
    RECORDING_DOMAINS = "recording_domains"
    PAGEVIEWS = "pageviews"


@frozen
class WebsiteCandidate:
    domain: str
    source: WebsiteSource
    # Pageviews on the domain over the last SETUP_WEBSITE_DAYS days, only for the pageviews source.
    pageviews: int | None = None


@frozen
class EngineCheckCount:
    engine: str
    checks: int


@frozen
class SetupContext:
    """What PostHog already knows about the project, so setup can start from it."""

    websites: tuple[WebsiteCandidate, ...]
    own_domains: tuple[str, ...]
    active_prompts: int
    max_active_prompts: int
    # Unarchived prompts that are turned off, which no run checks.
    paused_prompts: int
    keywords: int
    has_checks: bool
    ai_data_processing_approved: bool
    first_run_available: bool
    # The engines as the project runs them now, defaults included, for choosing which ones to track.
    engines: tuple[EngineSetting, ...]
    prompt_target: int
    prompt_count_max: int
    # The window, in days, of the pageview hosts among the websites.
    website_days: int
    checks_running: bool = False
    first_run_checks: tuple[EngineCheckCount, ...] = ()


class SetupStep(LabeledStrEnum):
    BRAND = "brand"
    RESEARCH = "research"
    PROMPTS = "prompts"
    KEYWORDS = "keywords"
    FIRST_RUN = "first_run"


class SetupStepStatus(LabeledStrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    SKIPPED = "skipped"
    FAILED = "failed"


@frozen
class SetupStepState:
    step: SetupStep
    status: SetupStepStatus
    # How many prompts or keywords the step added.
    added: int = 0
    requested: int = 0
    detail: str = ""


@frozen
class SetupRequest:
    domain: str
    brand: str = ""
    description: str = ""
    # Each check is a paid call to every enabled engine, so the first run is queued only when asked for.
    run_first_check: bool = False
    # The engines to track. Every other engine is turned off. None keeps the current settings.
    engines: tuple[str, ...] | None = None
    # Queue the first run and nothing else: no brand, prompts or keywords, and no engine change.
    only_first_run: bool = False
    # With only_first_run, turn on every paused prompt first, such as the ones a configure-only setup saved.
    activate_paused_prompts: bool = False
    prompt_count: int = SETUP_PROMPT_COUNT


@frozen
class SetupJob:
    id: str
    status: SuggestionJobStatus
    steps: tuple[SetupStepState, ...] = ()
    error: str = ""


class SetupJobNotFoundError(Exception):
    pass


class SetupAlreadyRunningError(Exception):
    """The team already has a setup job pending. `job_id` is that job, so a client can follow it instead."""

    def __init__(self, job_id: str) -> None:
        super().__init__(job_id)
        self.job_id = job_id


class SetupRequestError(Exception):
    """The setup request cannot start. The message is safe to show the user."""
