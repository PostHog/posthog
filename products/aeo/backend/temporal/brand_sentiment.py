"""Scores brand sentiment for one citation run.

The aspect sentiment model and its ONNX dependencies are only in the AEO worker image, so the runner cannot
classify inline: it starts this workflow, and the activity reads the run's answers back from Postgres, scores each
sentence about the brand as a (sentence, brand) pair, and writes the label and score to the check rows. With time
left, it scores the sentences that name each other catalog brand the same way, and writes those labels to the
answer's brand rows.
"""

from __future__ import annotations

import re
import time
import uuid
import asyncio
import datetime as dt
import dataclasses
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

import structlog
from temporalio import activity, workflow
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.exceptions_capture import capture_exception
from posthog.models.team import Team
from posthog.onnx_model_integrity import ModelIntegrityError
from posthog.sync import database_sync_to_async
from posthog.temporal.common.base import PostHogWorkflow
from posthog.temporal.common.client import sync_connect
from posthog.temporal.common.utils import close_db_connections
from posthog.token_bucket import BucketDecision, BucketUnavailable, Budget, consume, peek

from products.aeo.backend import aspect_model, sentiment_shadow
from products.aeo.backend.brand import brand_names, brand_pattern
from products.aeo.backend.catalog import own_domains
from products.aeo.backend.check_brands import MAX_STORED_MENTIONS
from products.aeo.backend.engines import own_domains_key
from products.aeo.backend.facade.contracts import BrandKind
from products.aeo.backend.models import AEOCheckBrand, AEOCitationCheck
from products.aeo.backend.sentiment import (
    SENTIMENT_LABELER,
    UNSCORABLE,
    AnswerSentiment,
    BrandSentence,
    SentenceSentiment,
    aggregate_sentiment,
    brand_sentences,
    mention_sentences,
    name_sentences,
    sentence_sentiment,
    stored_mention_spans,
)
from products.aeo.backend.stored_results import bump_data_version_on_commit

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

logger = structlog.get_logger(__name__)

WORKFLOW_NAME = "aeo-brand-sentiment"
CLASSIFY_TIMEOUT = dt.timedelta(minutes=15)
# Stops starting new answers well inside the timeout, so the last one still has time to finish.
SCORING_BUDGET = dt.timedelta(minutes=10)
# Each answer's score is saved as soon as it is classified, so progress shows up while a pass runs.
ANSWERS_PER_WRITE = 1
# Brand rows are short, a few sentences each, so they are saved in larger groups.
BRANDS_PER_WRITE = 20
# A pass picks its rows by id, then reads the answers' text a page at a time as it reaches them. An answer can run to
# tens of thousands of characters, so reading every picked answer up front would hold far more than a pass scores.
ANSWERS_PER_PAGE = 50
# Answers scored before the setting was turned on, or missed by a failed run, are picked up from
# this far back, which matches the window the prompt report shows.
BACKLOG_WINDOW = dt.timedelta(days=30)
MAX_ROWS_PER_RUN = 2000
# The shadow labelers stop this long before the activity's timeout, so the pass always returns in time.
SHADOW_TIMEOUT_MARGIN = dt.timedelta(minutes=2)
# Answers and brand rows each team may send to the model outside its own runs' answers, shared by every pass. Each
# pass continues as new with a fresh time budget, so without this a team whose rows keep going stale, such as by
# editing a brand's aliases over and over, could hold the worker. A labeler bump rescores a large team's window over
# days, newest first. The run's own answers don't count: the citation run that produced them is already metered.
INFERENCE_BUDGET = Budget(burst=2 * MAX_ROWS_PER_RUN, per_hour=2000)


@dataclasses.dataclass(frozen=True)
class AEOBrandSentimentInputs:
    team_id: int
    # None scores only the backlog, for passes that no citation run started.
    run_id: str | None = None


@dataclasses.dataclass(frozen=True)
class _PendingAnswer:
    check_id: str
    sentences: list[BrandSentence]
    # Per sentence, the own brand's name as the answer writes it, which the model reads that sentence against.
    aspects: list[str]
    # The same name for the shadow labelers, or "" when the answer names more than one own brand.
    brand: str = ""
    # From the run that started the pass, so it is not charged to the inference budget.
    in_run: bool = False


@dataclasses.dataclass(frozen=True)
class _PendingBrand:
    """One brand row of an answer, with the sentences that name that brand."""

    check_brand_id: str
    sentences: list[BrandSentence]
    check_id: str = ""
    brand: str = ""


@dataclasses.dataclass(frozen=True)
class _ScoredAnswer:
    check_id: str
    sentiment: AnswerSentiment
    sentences: list[SentenceSentiment]
    # The model's output per sentence, which the shadow labels again without running the model a second time.
    probabilities: list[dict[str, float]]
    latency_ms: int


@dataclasses.dataclass(frozen=True)
class _PendingBatch:
    answers: list[_PendingAnswer]
    # The own domains the sentences were picked for. A score is written only while a check still carries it.
    own_domains_key: str
    # Checks that name the brand only inside links. They are marked, so the next pass moves past them.
    unscorable: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(frozen=True)
class _AnswerQueue:
    """The checks a pass will score, by id, in the order it scores them."""

    check_ids: list[str]
    # The own domains the checks were picked for. A score is written only while a check still carries it.
    own_domains_key: str
    target_domains: list[str]
    # The checks of the run that started the pass, which the inference budget does not charge.
    run_check_ids: frozenset[str] = frozenset()


def _answer_queue(inputs: AEOBrandSentimentInputs) -> _AnswerQueue:
    """The run's answers to score, then the team's other answers to score from the backlog window, newest first,
    capped so one activity never scans an unbounded history. An answer waits to be scored until the current
    labeler has read it, so a new labeler rescores the window on its own.

    Newest first keeps the recent days complete when there is more to score than a pass can do: the oldest rows
    leave the window before anyone reads them.

    Only answers that name the brand count toward the cap: an answer without a mention stays NULL
    forever, so letting it fill the slice would starve newer answers that can be scored. It reads the stored
    `names_brand`, not the answer text, because every pass of a backlog chain runs this query again. A check
    recorded before that column existed waits for the own-citation reconcile to fill it.

    Two concurrent runs can both pick up the same backlog row. The writes are idempotent (the same
    text scores the same), so that only costs a duplicate classification, and no transaction is
    held across the model call that a row lock could ride on."""
    target_domains = own_domains(inputs.team_id)
    key = own_domains_key(target_domains)
    if not brand_names(target_domains):
        return _AnswerQueue(check_ids=[], own_domains_key=key, target_domains=target_domains)
    # A check with another key waits for the own-citation reconcile, which clears what it scored before.
    unscored = AEOCitationCheck.objects.for_team(inputs.team_id).filter(
        Q(brand_sentiment_labeler__isnull=True) | ~Q(brand_sentiment_labeler=SENTIMENT_LABELER),
        check_failed=False,
        own_domains_key=key,
        names_brand=True,
    )
    run_ids: list[uuid.UUID] = []
    backlog = unscored
    if inputs.run_id:
        run_ids = list(unscored.filter(run_id=inputs.run_id).order_by("created_at").values_list("id", flat=True))
        backlog = unscored.exclude(run_id=inputs.run_id)
    backlog_ids = list(
        backlog.filter(created_at__gte=timezone.now() - BACKLOG_WINDOW)
        .order_by("-created_at")
        .values_list("id", flat=True)[: max(0, MAX_ROWS_PER_RUN - len(run_ids))]
    )
    return _AnswerQueue(
        check_ids=[str(check_id) for check_id in [*run_ids, *backlog_ids]],
        own_domains_key=key,
        target_domains=target_domains,
        run_check_ids=frozenset(str(check_id) for check_id in run_ids),
    )


def _load_answer_page(team_id: int, queue: _AnswerQueue, check_ids: Sequence[str]) -> _PendingBatch:
    """The sentences of one page of the queue's answers, in queue order."""
    texts = dict(AEOCitationCheck.objects.for_team(team_id).filter(id__in=check_ids).values_list("id", "answer_text"))
    pattern = brand_pattern(queue.target_domains)
    fallback = brand_names(queue.target_domains)[0]
    pending = []
    unscorable = []
    for check_id in check_ids:
        text = texts.get(uuid.UUID(check_id))
        sentences = brand_sentences(text, queue.target_domains)
        if not sentences:
            unscorable.append(check_id)
            continue
        pending.append(
            _PendingAnswer(
                check_id=check_id,
                sentences=sentences,
                aspects=_own_aspects(text or "", sentences, pattern, fallback),
                brand=_shadow_brand(sentences, pattern),
                in_run=check_id in queue.run_check_ids,
            )
        )
    return _PendingBatch(answers=pending, own_domains_key=queue.own_domains_key, unscorable=unscorable)


def _own_aspects(
    text: str, sentences: Sequence[BrandSentence], pattern: re.Pattern[str] | None, fallback: str
) -> list[str]:
    """Per sentence, the own brand's name the model reads it against: the first one the sentence writes, so an
    answer about two own brands judges each sentence for the brand it names. A sentence under a brand heading may
    not repeat the name, so it takes the name of the sentence before it, or the answer's first name."""
    names = (pattern.search(text, sentence.start, sentence.end) for sentence in sentences) if pattern else iter(())
    current = next((match.group(0) for match in names if match), fallback)
    aspects = []
    for sentence in sentences:
        if pattern and (match := pattern.search(text, sentence.start, sentence.end)):
            current = match.group(0)
        aspects.append(current)
    return aspects


def _mark_checks_unscorable(team_id: int, own_domains_key: str, check_ids: list[str]) -> int:
    """Record that the current labeler read these checks and found no sentence outside links, so the next pass
    moves past them. A label an older labeler gave goes too, since the current one would not give it."""
    with transaction.atomic():
        marked = (
            AEOCitationCheck.objects.for_team(team_id)
            .filter(id__in=check_ids, own_domains_key=own_domains_key)
            .update(
                brand_sentiment=None,
                brand_sentiment_score=None,
                brand_sentiment_sentences=[],
                brand_sentiment_labeler=SENTIMENT_LABELER,
            )
        )
        bump_data_version_on_commit(team_id)
    return marked


def _shadow_brand(sentences: Sequence[BrandSentence], pattern: re.Pattern[str] | None) -> str:
    """The own brand's name as the answer writes it, or "" when the answer names more than one own brand.

    The live label reads the sentences of every own brand, and the shadow labelers judge one brand by name. An
    answer that names two own brands would compare different targets, so it gets no shadow label."""
    matches = [match for sentence in sentences for match in pattern.finditer(sentence.text)] if pattern else []
    if len({match.group(0).lower() for match in matches}) != 1:
        return ""
    return matches[0].group(0)


def _write_scores(team_id: int, own_domains_key: str, scored: Sequence[_ScoredAnswer]) -> int:
    """Write the scores of the checks that still carry the key they were picked with, and return how many.

    The own domains can change while the model runs. The row locks order this write against the
    reconcile, which re-keys a check and clears its score in one update."""
    checks = AEOCitationCheck.objects.for_team(team_id)
    with transaction.atomic():
        current = {
            str(check_id)
            for check_id in checks.select_for_update()
            .filter(id__in=[answer.check_id for answer in scored], own_domains_key=own_domains_key)
            .values_list("id", flat=True)
        }
        rows = [
            AEOCitationCheck(
                id=answer.check_id,
                brand_sentiment=answer.sentiment.label,
                brand_sentiment_score=answer.sentiment.score,
                brand_sentiment_sentences=[dataclasses.asdict(sentence) for sentence in answer.sentences],
                brand_sentiment_labeler=SENTIMENT_LABELER,
            )
            for answer in scored
            if answer.check_id in current
        ]
        checks.bulk_update(
            rows,
            ["brand_sentiment", "brand_sentiment_score", "brand_sentiment_sentences", "brand_sentiment_labeler"],
        )
        bump_data_version_on_commit(team_id)
    return len(rows)


@dataclasses.dataclass(frozen=True)
class _PendingBrands:
    brands: list[_PendingBrand]
    # Rows whose mentions no sentence of the answer holds. They are marked, so the next pass moves past them.
    unscorable: list[str]


def _brand_rows_to_score(team_id: int) -> QuerySet[AEOCheckBrand]:
    """The window's brand rows of other brands that the current labeler has not read."""
    return (
        AEOCheckBrand.objects.for_team(team_id)
        .filter(
            Q(sentiment_labeler__isnull=True) | ~Q(sentiment_labeler=SENTIMENT_LABELER),
            created_at__gte=timezone.now() - BACKLOG_WINDOW,
            mentioned=True,
        )
        .exclude(mentions=[])
        .exclude(brand__kind=BrandKind.OWN)
    )


@dataclasses.dataclass(frozen=True)
class _BrandRef:
    """One brand row to score, without the answer's text."""

    check_brand_id: str
    check_id: str
    mentions: list[dict[str, Any]]
    brand: str
    aliases: list[str]


def _brand_queue(team_id: int) -> list[_BrandRef]:
    """The brand rows to score, competitors first, then the other catalog brands, each newest first, capped like
    the answers. Rankings reads only the competitors, and they are a small share of the rows, so they never wait
    behind the other brands an answer happens to name. The own brand's sentiment is on the check, so its rows are
    skipped."""
    to_score = _brand_rows_to_score(team_id).order_by("-created_at", "id")
    fields = ("id", "citation_check_id", "mentions", "brand__name", "brand__aliases")
    rows = list(to_score.filter(brand__kind=BrandKind.COMPETITOR).values_list(*fields)[:MAX_ROWS_PER_RUN])
    if len(rows) < MAX_ROWS_PER_RUN:
        rows += to_score.exclude(brand__kind=BrandKind.COMPETITOR).values_list(*fields)[: MAX_ROWS_PER_RUN - len(rows)]
    return [
        _BrandRef(
            check_brand_id=str(row_id), check_id=str(check_id), mentions=mentions, brand=name, aliases=aliases or []
        )
        for row_id, check_id, mentions, name, aliases in rows
    ]


def _load_brand_page(team_id: int, refs: Sequence[_BrandRef]) -> _PendingBrands:
    """The sentences of one page of brand rows. They are the ones that hold the mentions the row stored, by their
    offsets, so a name with punctuation such as `Dr. Martens` stays whole. A row stores only the first mentions, so
    when all of those sit in links, the sentences are the ones that name the brand anywhere outside links."""
    texts = {
        str(check_id): text
        for check_id, text in AEOCitationCheck.objects.for_team(team_id)
        .filter(id__in={ref.check_id for ref in refs}, check_failed=False)
        .values_list("id", "answer_text")
    }
    brands: list[_PendingBrand] = []
    unscorable: list[str] = []
    for ref in refs:
        text = texts.get(ref.check_id) or ""
        sentences = mention_sentences(text, stored_mention_spans(text, ref.mentions))
        if not sentences and len(ref.mentions) >= MAX_STORED_MENTIONS:
            sentences = name_sentences(text, [ref.brand, *ref.aliases])
        if sentences:
            brands.append(
                _PendingBrand(
                    check_brand_id=ref.check_brand_id, sentences=sentences, check_id=ref.check_id, brand=ref.brand
                )
            )
        else:
            unscorable.append(ref.check_brand_id)
    return _PendingBrands(brands=brands, unscorable=unscorable)


def _mark_unscorable(team_id: int, row_ids: list[str]) -> int:
    return (
        _brand_rows_to_score(team_id)
        .filter(id__in=row_ids)
        .update(sentiment=UNSCORABLE, sentiment_score=None, sentiment_labeler=SENTIMENT_LABELER)
    )


def _write_brand_scores(team_id: int, scored: Mapping[str, AnswerSentiment]) -> int:
    """Write the scores of brand rows. A row that a re-resolve replaced while the model ran is gone, so
    its score lands nowhere and the new row waits for the next pass."""
    rows = [
        AEOCheckBrand(
            id=row_id, sentiment=sentiment.label, sentiment_score=sentiment.score, sentiment_labeler=SENTIMENT_LABELER
        )
        for row_id, sentiment in scored.items()
    ]
    with transaction.atomic():
        written = AEOCheckBrand.objects.for_team(team_id).bulk_update(
            rows, ["sentiment", "sentiment_score", "sentiment_labeler"]
        )
        bump_data_version_on_commit(team_id)
    return written


def _scoring_can_run(team_id: int) -> bool:
    # The tasks module starts this workflow, so the import cannot sit at the top.
    from products.aeo.backend.tasks.tasks import sentiment_scoring_can_run  # noqa: PLC0415 -- import cycle

    team = Team.objects.select_related("organization").filter(id=team_id).first()
    return team is not None and sentiment_scoring_can_run(team)


def _inference_budget_key(team_id: int) -> str:
    return f"aeo_sentiment_inference:{team_id}"


async def _inference_budget_spent(team_id: int) -> bool:
    """Whether the budget holds less than one group of brand rows. A backlog pass then stops before it reads
    anything, so the chain ends instead of continuing as new each time a few tokens refill. The charges below
    still enforce the budget, since this read can race a concurrent pass."""
    decision = await asyncio.to_thread(peek, _inference_budget_key(team_id), INFERENCE_BUDGET)
    return isinstance(decision, BucketDecision) and decision.remaining < BRANDS_PER_WRITE


async def _within_inference_budget(team_id: int, cost: int) -> bool:
    """Charge `cost` rows to the team's inference budget, and say whether the pass may classify them. When Redis
    cannot answer, the pass goes on: the time budget still bounds it."""
    if cost == 0:
        return True
    decision = await asyncio.to_thread(consume, _inference_budget_key(team_id), INFERENCE_BUDGET, cost)
    if isinstance(decision, BucketUnavailable):
        return True
    if not decision.allowed:
        logger.info("aeo_brand_sentiment_budget_exhausted", team_id=team_id, retry_after=decision.retry_after)
    return decision.allowed


async def _classify(sentences: Sequence[BrandSentence], aspect: str) -> list[dict[str, float]]:
    return await aspect_model.classify_in_executor([sentence.text for sentence in sentences], aspect)


async def _classify_each(sentences: Sequence[BrandSentence], aspects: Sequence[str]) -> list[dict[str, float]]:
    """Per sentence, its scores against its own aspect, with one model call per aspect."""
    scores: dict[int, dict[str, float]] = {}
    for aspect in dict.fromkeys(aspects):
        indexes = [index for index, sentence_aspect in enumerate(aspects) if sentence_aspect == aspect]
        results = await _classify([sentences[index] for index in indexes], aspect)
        scores.update(zip(indexes, results))
    return [scores[index] for index in range(len(sentences))]


@activity.defn
@close_db_connections
async def classify_aeo_brand_sentiment(inputs: AEOBrandSentimentInputs) -> dict[str, Any]:
    """Score the run's answers that name the brand and have no sentiment yet, then the backlog, for as
    long as the time budget allows.

    A missing model, or one that fails its SHA256 manifest, is a deployment problem, not a data problem, so
    the activity reports it and leaves the rows unscored instead of retrying: the next run picks nothing up
    either, and the rows read as "not scored yet" until the worker image carries the model."""
    started = time.monotonic()
    if not await database_sync_to_async(_scoring_can_run, thread_sensitive=False)(inputs.team_id):
        logger.info("aeo_brand_sentiment_ineligible", team_id=inputs.team_id, run_id=inputs.run_id)
        return {"scored": 0, "answers": 0, "brands_scored": 0, "skipped": "ineligible"}
    if inputs.run_id is None and await _inference_budget_spent(inputs.team_id):
        return {"scored": 0, "answers": 0, "brands_scored": 0, "skipped": "budget"}
    queue = await database_sync_to_async(_answer_queue, thread_sensitive=False)(inputs)
    brand_refs = await database_sync_to_async(_brand_queue, thread_sensitive=False)(inputs.team_id)
    if not queue.check_ids and not brand_refs:
        return {"scored": 0, "answers": 0, "brands_scored": 0}

    # Fails fast when the worker image lacks the model or its ONNX dependencies, before any answer is classified.
    try:
        await asyncio.to_thread(aspect_model.load)
    except (ImportError, FileNotFoundError, ModelIntegrityError) as error:
        return _model_unavailable(inputs, len(queue.check_ids), error)

    # A pass that runs out of time keeps what it saved; the rest waits for the next pass instead of a
    # retry that would classify it all again.
    pass_ = _Pass(inputs=inputs, deadline=time.monotonic() + SCORING_BUDGET.total_seconds())
    try:
        await _score_answers(pass_, queue)
        # Other brands go second, so the own brand's sentiment never waits behind them.
        await _score_brands(pass_, brand_refs)
    except _ModelUnavailable as unavailable:
        return _model_unavailable(inputs, len(queue.check_ids), unavailable.error)

    logger.info(
        "aeo_brand_sentiment_scored",
        team_id=inputs.team_id,
        run_id=inputs.run_id,
        scored=pass_.written,
        answers=pass_.classified,
        answers_unread=len(queue.check_ids) - pass_.answers_read,
        brands_scored=pass_.brands_written,
        brands_unread=len(brand_refs) - pass_.brands_read,
    )
    await _record_shadow(inputs.team_id, pass_.shadow_mentions, started=started)
    return {"scored": pass_.written, "answers": pass_.classified, "brands_scored": pass_.brands_written}


class _ModelUnavailable(Exception):
    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


@dataclasses.dataclass(frozen=False)  # the counters grow as the pass scores
class _Pass:
    """What one activity has scored so far."""

    inputs: AEOBrandSentimentInputs
    deadline: float
    written: int = 0
    classified: int = 0
    answers_read: int = 0
    brands_written: int = 0
    brands_classified: int = 0
    brands_read: int = 0
    shadow_mentions: list[sentiment_shadow.ShadowMention] = dataclasses.field(default_factory=list)

    def out_of_time(self, unsaved: int = 0) -> bool:
        # The first answer is always scored, so a pass that starts late still makes progress. `unsaved` counts what
        # the current group has classified but not written yet.
        return (self.classified + self.brands_classified + unsaved) > 0 and time.monotonic() > self.deadline


async def _score_answers(pass_: _Pass, queue: _AnswerQueue) -> None:
    team_id = pass_.inputs.team_id
    for page_start in range(0, len(queue.check_ids), ANSWERS_PER_PAGE):
        if pass_.out_of_time():
            return
        page_ids = queue.check_ids[page_start : page_start + ANSWERS_PER_PAGE]
        batch = await database_sync_to_async(_load_answer_page, thread_sensitive=False)(team_id, queue, page_ids)
        pass_.answers_read += len(page_ids)
        if batch.unscorable:
            await database_sync_to_async(_mark_checks_unscorable, thread_sensitive=False)(
                team_id, batch.own_domains_key, batch.unscorable
            )
        for start in range(0, len(batch.answers), ANSWERS_PER_WRITE):
            if pass_.out_of_time():
                return
            group = batch.answers[start : start + ANSWERS_PER_WRITE]
            if not await _within_inference_budget(team_id, sum(not answer.in_run for answer in group)):
                return
            scored: list[_ScoredAnswer] = []
            for answer in group:
                started = time.monotonic()
                try:
                    sentence_scores = await _classify_each(answer.sentences, answer.aspects)
                except (ImportError, FileNotFoundError, ModelIntegrityError) as error:
                    raise _ModelUnavailable(error) from error
                sentiment = aggregate_sentiment(sentence_scores)
                if sentiment is not None:
                    scored.append(
                        _ScoredAnswer(
                            check_id=answer.check_id,
                            sentiment=sentiment,
                            sentences=[
                                sentence_sentiment(sentence, scores)
                                for sentence, scores in zip(answer.sentences, sentence_scores)
                            ],
                            probabilities=sentence_scores,
                            latency_ms=_elapsed_ms(started),
                        )
                    )
            pass_.written += await database_sync_to_async(_write_scores, thread_sensitive=False)(
                team_id, batch.own_domains_key, scored
            )
            pass_.shadow_mentions.extend(_own_shadow_mentions(group, scored))
            pass_.classified += len(group)
            activity.heartbeat(pass_.classified)


async def _score_brands(pass_: _Pass, refs: Sequence[_BrandRef]) -> None:
    team_id = pass_.inputs.team_id
    for start in range(0, len(refs), BRANDS_PER_WRITE):
        if pass_.out_of_time():
            return
        page = await database_sync_to_async(_load_brand_page, thread_sensitive=False)(
            team_id, refs[start : start + BRANDS_PER_WRITE]
        )
        pass_.brands_read += len(refs[start : start + BRANDS_PER_WRITE])
        if page.unscorable:
            await database_sync_to_async(_mark_unscorable, thread_sensitive=False)(team_id, page.unscorable)
        if not page.brands:
            continue
        if not await _within_inference_budget(team_id, len(page.brands)):
            return
        brand_scores: dict[str, AnswerSentiment] = {}
        classified: list[_PendingBrand] = []
        shadow: list[sentiment_shadow.ShadowMention] = []
        for brand in page.brands:
            # Each brand is its own model call, so the deadline is checked before each one. A pass that stops
            # here still writes what the page has scored.
            if pass_.out_of_time(unsaved=len(classified)):
                break
            started = time.monotonic()
            try:
                probabilities = await _classify(brand.sentences, brand.brand)
            except (ImportError, FileNotFoundError, ModelIntegrityError) as error:
                raise _ModelUnavailable(error) from error
            classified.append(brand)
            sentiment = aggregate_sentiment(probabilities)
            if sentiment is not None:
                brand_scores[brand.check_brand_id] = sentiment
                shadow.append(_brand_shadow_mention(brand, sentiment, probabilities, _elapsed_ms(started)))
        pass_.brands_written += await database_sync_to_async(_write_brand_scores, thread_sensitive=False)(
            team_id, brand_scores
        )
        pass_.shadow_mentions.extend(shadow)
        pass_.brands_classified += len(classified)
        activity.heartbeat(pass_.classified + pass_.brands_classified)
        if len(classified) < len(page.brands):
            return


async def _record_shadow(team_id: int, mentions: list[sentiment_shadow.ShadowMention], *, started: float) -> None:
    """Hand the mentions this pass scored to the shadow labelers when the team has them on. The live scores are
    already written, so the shadow can only add time to the pass, never change its result, and it stops well
    inside the activity timeout."""
    if not mentions or not await database_sync_to_async(sentiment_shadow.enabled, thread_sensitive=False)(team_id):
        return
    deadline = min(
        started + (CLASSIFY_TIMEOUT - SHADOW_TIMEOUT_MARGIN).total_seconds(),
        time.monotonic() + sentiment_shadow.SHADOW_BUDGET_SECONDS,
    )
    await sentiment_shadow.record(team_id, mentions, deadline=deadline)


def _own_shadow_mentions(
    group: Sequence[_PendingAnswer], scored: Sequence[_ScoredAnswer]
) -> list[sentiment_shadow.ShadowMention]:
    by_check = {answer.check_id: answer for answer in group}
    return [
        sentiment_shadow.ShadowMention(
            check_id=answer.check_id,
            brand=by_check[answer.check_id].brand,
            kind="own",
            sentences=tuple(sentence.text for sentence in by_check[answer.check_id].sentences),
            live_label=answer.sentiment.label,
            live_score=answer.sentiment.score,
            sentence_probabilities=tuple(answer.probabilities),
            latency_ms=answer.latency_ms,
        )
        for answer in scored
        if by_check[answer.check_id].brand
    ]


def _brand_shadow_mention(
    brand: _PendingBrand, sentiment: AnswerSentiment, probabilities: Sequence[Mapping[str, float]], latency_ms: int
) -> sentiment_shadow.ShadowMention:
    return sentiment_shadow.ShadowMention(
        check_id=brand.check_id,
        brand=brand.brand,
        kind="competitor",
        sentences=tuple(sentence.text for sentence in brand.sentences),
        live_label=sentiment.label,
        live_score=sentiment.score,
        sentence_probabilities=tuple(probabilities),
        latency_ms=latency_ms,
    )


def _elapsed_ms(started: float) -> int:
    return round(1000 * (time.monotonic() - started))


def _model_unavailable(inputs: AEOBrandSentimentInputs, answers: int, error: Exception) -> dict[str, Any]:
    logger.warning(
        "aeo_brand_sentiment_model_unavailable", team_id=inputs.team_id, run_id=inputs.run_id, error=str(error)
    )
    if isinstance(error, ModelIntegrityError):
        # A model file that changed after the bake is a possible tampering, not only a broken image.
        capture_exception(error)
    return {"scored": 0, "answers": answers, "error": "model_unavailable"}


@workflow.defn(name=WORKFLOW_NAME)
class AEOBrandSentimentWorkflow(PostHogWorkflow):
    inputs_cls = AEOBrandSentimentInputs

    @workflow.run
    async def run(self, inputs: AEOBrandSentimentInputs) -> dict[str, Any]:
        result = await workflow.execute_activity(
            classify_aeo_brand_sentiment,
            inputs,
            start_to_close_timeout=CLASSIFY_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=3, initial_interval=dt.timedelta(seconds=30)),
        )
        if backlog_continues(inputs, result):
            workflow.continue_as_new(inputs)
        return result


def backlog_continues(inputs: AEOBrandSentimentInputs, result: Mapping[str, Any]) -> bool:
    """Whether a backlog pass starts the next one at once. A pass stops at its time budget, and waiting for the
    next beat would leave the worker idle half the time while rows wait. It goes on while a pass writes scores, and
    stops once one finds nothing left or fails, so the beat picks it up again."""
    return inputs.run_id is None and "error" not in result and (result["scored"] + result["brands_scored"]) > 0


def _start(
    team_id: int,
    run_id: str | None,
    workflow_id: str,
    *,
    id_reuse_policy: WorkflowIDReusePolicy,
    id_conflict_policy: WorkflowIDConflictPolicy = WorkflowIDConflictPolicy.UNSPECIFIED,
) -> str:
    client = sync_connect()
    asyncio.run(
        client.start_workflow(
            WORKFLOW_NAME,
            AEOBrandSentimentInputs(team_id=team_id, run_id=run_id),
            id=workflow_id,
            task_queue=settings.AEO_TASK_QUEUE,
            id_reuse_policy=id_reuse_policy,
            id_conflict_policy=id_conflict_policy,
        )
    )
    return workflow_id


def start_backlog_sentiment_scoring(team_id: int) -> str:
    """Scores the team's unscored backlog. A request while a pass is still scoring gets that workflow
    back, so repeated requests never classify the same answers in parallel."""
    return _start(
        team_id,
        None,
        f"{WORKFLOW_NAME}-{team_id}-backlog",
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


def start_brand_sentiment_workflow(team_id: int, run_id: str) -> None:
    """Fire-and-forget: the citation run is already recorded, so a Temporal outage only means
    this run's answers stay unscored."""
    try:
        _start(
            team_id,
            run_id,
            f"{WORKFLOW_NAME}-{team_id}-{run_id}",
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
        )
    except WorkflowAlreadyStartedError:
        logger.info("aeo_brand_sentiment_already_started", team_id=team_id, run_id=run_id)
    except Exception as error:
        logger.exception("aeo_brand_sentiment_start_failed", team_id=team_id, run_id=run_id, error=str(error)[:300])
        capture_exception(error)
    else:
        logger.info("aeo_brand_sentiment_started", team_id=team_id, run_id=run_id)


WORKFLOWS = [AEOBrandSentimentWorkflow]
ACTIVITIES: list[ActivityDefinition] = [classify_aeo_brand_sentiment]
