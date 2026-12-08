"""How an answer engine's reply speaks about the brand.

Only the sentences about the brand are scored, so praise of a competitor in the same answer does not count as
praise of the brand. A sentence is about the brand when it names it outside a link, or when it sits in a section
whose heading names it. The classifier is the aspect sentiment model in `aspect_model.py`, which reads each
(sentence, brand) pair on the AEO Temporal queue; this module prepares its input and folds its output back into
one label per answer.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from posthog.dataclasses import frozen

from products.aeo.backend.brand import brand_pattern

SENTIMENT_LABELS = ("negative", "neutral", "positive")
# A mention is positive when any of its sentences reaches ASPECT_POSITIVE, negative when any reaches ASPECT_NEGATIVE,
# and mixed when both happen. The thresholds come from a benchmark on 42 labelled answers: tuned on one half, checked
# on the other. Negative needs far more confidence, because the model reads plain facts about limits as negative.
ASPECT_POSITIVE = 0.35
ASPECT_NEGATIVE = 0.95
MIXED = "mixed"
# Stored on a brand row whose mentions no sentence of the answer holds, so the backlog moves past it.
UNSCORABLE = "unscorable"
# Stored with each label. Change it when the model, its thresholds or the sentence picking change: the sentiment run
# then scores the rows labeled by the old version again, newest first, with no command to run.
SENTIMENT_LABELER = "aspect-deberta-v1"
# Bounds the classifier input per answer: an answer that names the brand in more sentences than
# this is scored on the first ones, and the model truncates a sentence longer than this anyway.
MAX_BRAND_SENTENCES = 20
MAX_SENTENCE_CHARS = 1000
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+|\n+")
# A markdown link, its title included, or a bare URL. A brand named only there is the engine pointing at a page,
# as in a bullet about a competitor that ends with `[Example vs Rival](https://...)`, not the answer speaking
# about the brand.
_LINK = re.compile(r"\[[^\[\]\n]*\]\((?:[^()\s]|\([^()\s]*\))*\)|https?://[^\s<>()\[\]]+")
# A markdown heading, or a line that is only bold text, such as `**Example strengths:**`, which answers use as one.
_HEADING = re.compile(r"#{1,6}(?=\s)|\*\*[^*\n]+\*\*:?$")
# A heading that compares brands titles a section about all of them, so it does not make the section the brand's.
_COMPARISON = re.compile(r"\bvs\b|\bversus\b", re.IGNORECASE)
# Bold-line headings rank below every markdown level, so any heading ends their section.
_BOLD_HEADING_LEVEL = 7


@frozen
class AnswerSentiment:
    label: str
    score: float


@frozen
class BrandSentence:
    """One sentence of an answer that names the brand. `start` and `end` are offsets into the answer
    text in Unicode code points, and cover the whole trimmed sentence even when `text` is cut short."""

    start: int
    end: int
    text: str


@frozen
class MentionSpan:
    """Where a stored mention sits in the answer text, as offsets in Unicode code points."""

    start: int
    end: int


@frozen
class SentenceSentiment:
    start: int
    end: int
    label: str
    score: float


def brand_sentences(answer_text: str | None, target_domains: list[str]) -> list[BrandSentence]:
    """The sentences of an answer that name the brand, in order, trimmed and bounded."""
    return matching_sentences(answer_text, brand_pattern(target_domains))


def mention_sentences(answer_text: str | None, spans: Iterable[MentionSpan]) -> list[BrandSentence]:
    """The sentences of an answer that hold one of the mention spans, in order, trimmed and bounded.

    `spans` come from the offsets `AEOCheckBrand.mentions` stores. A break
    inside a mention, or right after punctuation that ends one, does not end the sentence, so `Dr. Martens is
    fast.` and `Yahoo! is fast.` each stay one sentence with their brand in it."""
    mentions = sorted(spans, key=lambda span: (span.start, span.end))
    if not answer_text or not mentions:
        return []
    links = [match.span() for match in _LINK.finditer(answer_text)]
    mentions = [span for span in mentions if not any(start <= span.start < end for start, end in links)]
    if not mentions:
        return []

    def in_mention(position: int) -> bool:
        return any(span.start <= position < span.end for span in mentions)

    return _sentences(
        answer_text,
        wanted=lambda start, end: any(start < span.end and span.start < end for span in mentions),
        # The break's first character follows the punctuation that ends the sentence. A line end always breaks,
        # so a heading that ends with the name stays its own sentence.
        breaks_at=lambda break_start, break_end: (
            "\n" in answer_text[break_start:break_end]
            or (not in_mention(break_start - 1) and not in_mention(break_start))
        ),
    )


def stored_mention_spans(answer_text: str, mentions: list[dict[str, Any]]) -> list[MentionSpan]:
    """The mentions an `AEOCheckBrand` row stored, as spans of the answer. A span whose text no longer reads as
    the stored surface is left out, so a sentence is never picked for a mention it does not hold."""
    spans: list[MentionSpan] = []
    for mention in mentions:
        start, surface = mention.get("start"), mention.get("surface")
        if isinstance(start, int) and surface and answer_text[start : start + len(surface)] == surface:
            spans.append(MentionSpan(start=start, end=start + len(surface)))
    return spans


def matching_sentences(answer_text: str | None, pattern: re.Pattern[str] | None) -> list[BrandSentence]:
    """The sentences of an answer that the pattern matches outside links, in order, trimmed and bounded."""
    if not answer_text or pattern is None:
        return []
    # Blanked with spaces of the same length, so offsets and word boundaries stay where they were.
    prose = _LINK.sub(lambda link: " " * len(link.group()), answer_text)
    return _sentences(answer_text, wanted=lambda start, end: bool(pattern.search(prose, start, end)))


def name_sentences(answer_text: str | None, names: Iterable[str]) -> list[BrandSentence]:
    """The sentences of an answer that write one of the names as a whole word outside links, in order."""
    terms = sorted({name.strip() for name in names if name and name.strip()}, key=len, reverse=True)
    if not terms:
        return []
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, terms)) + r")(?!\w)", re.IGNORECASE)
    return matching_sentences(answer_text, pattern)


def _heading_level(text: str) -> int | None:
    match = _HEADING.match(text)
    if match is None:
        return None
    return len(match.group()) if match.group().startswith("#") else _BOLD_HEADING_LEVEL


def _sentences(
    answer_text: str,
    *,
    wanted: Callable[[int, int], bool],
    breaks_at: Callable[[int, int], bool] = lambda break_start, break_end: True,
) -> list[BrandSentence]:
    """The wanted sentences, and every sentence under a heading that is wanted, up to the next heading of the
    same or a higher level. Answers often name a brand once in a heading and list its pros and cons below."""
    sentences: list[BrandSentence] = []
    position = 0
    # The level of the heading whose section is the brand's, while inside one.
    section: int | None = None
    breaks = [match.span() for match in _SENTENCE_BREAK.finditer(answer_text) if breaks_at(*match.span())]
    for break_start, break_end in [*breaks, (len(answer_text), len(answer_text))]:
        raw = answer_text[position:break_start]
        text = raw.strip()
        start = position + len(raw) - len(raw.lstrip())
        position = break_end
        if not text:
            continue
        level = _heading_level(text)
        if level is not None and (section is None or level <= section):
            section = level if wanted(start, start + len(text)) and not _COMPARISON.search(text) else None
        if section is not None or wanted(start, start + len(text)):
            sentences.append(BrandSentence(start=start, end=start + len(text), text=text[:MAX_SENTENCE_CHARS]))
            if len(sentences) == MAX_BRAND_SENTENCES:
                break
    return sentences


def aspect_label(sentence_probabilities: Sequence[Mapping[str, float]]) -> str:
    """The mention's label from its sentences' probabilities: positive, negative, mixed or neutral."""
    positive = any(p.get("positive", 0.0) >= ASPECT_POSITIVE for p in sentence_probabilities)
    negative = any(p.get("negative", 0.0) >= ASPECT_NEGATIVE for p in sentence_probabilities)
    if positive and negative:
        return MIXED
    return "positive" if positive else "negative" if negative else "neutral"


def sentence_sentiment(sentence: BrandSentence, probabilities: Mapping[str, float]) -> SentenceSentiment:
    """The label of one sentence, with the thresholds of the answer's label."""
    label = aspect_label([probabilities])
    return SentenceSentiment(
        start=sentence.start, end=sentence.end, label=label, score=round(probabilities.get(label, 0.0), 4)
    )


def aggregate_sentiment(sentence_probabilities: Sequence[Mapping[str, float]]) -> AnswerSentiment | None:
    """One label for the answer from its brand sentences' probabilities.

    A mixed answer, recommended with a caveat, is stored as positive: Rankings shows three shares, and most answers
    that recommend a brand add some caveat. The score is the probability that decided the label: the strongest
    positive or negative sentence, or the mean neutral probability."""
    if not sentence_probabilities:
        return None
    label = aspect_label(sentence_probabilities)
    if label == MIXED:
        label = "positive"
    if label == "neutral":
        score = sum(p.get("neutral", 0.0) for p in sentence_probabilities) / len(sentence_probabilities)
    else:
        score = max(p.get(label, 0.0) for p in sentence_probabilities)
    return AnswerSentiment(label=label, score=round(score, 4))
