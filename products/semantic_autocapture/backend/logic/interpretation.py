"""
One model reading per signature: the intent behind the interaction and a candidate event name.

The rendered sentence describes the DOM. Embedding it would group signatures by page and markup
vocabulary rather than by what the person meant to do, so the model restates each one as an intent
first and the pipeline embeds that. The sentence stays as the evidence a reviewer checks.

One control on several pages reads the same once the page is set aside, so it gets one reading that
every page shares. Asked page by page, the model named the second occurrence differently or, given its
own earlier name as an example, left it empty.
"""

from __future__ import annotations

import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial

from openai import OpenAI
from openai.types.chat import ChatCompletionMessageParam
from openai.types.shared_params import ResponseFormatJSONSchema
from pydantic import BaseModel, ConfigDict

from posthog.llm.gateway_client import build_openai_client, team_distinct_id

from ..facade.contracts import InteractionSignature, SignatureInterpretation
from .rendering import render_signature

# The gateway's product_analytics route allows this model and no other.
MODEL = "gpt-4.1-mini"
AI_PRODUCT = "semantic_autocapture"
BATCH_SIZE = 25
# Batches asked at once. Batches in one wave do not see each other's names, only those of earlier waves, so a larger
# wave is faster but gives one control more chances to get two names.
INTERPRET_CONCURRENCY = 4
# Names already given, handed to every later batch so one control is not renamed per batch.
MAX_VOCABULARY = 300
# The model sometimes returns an empty reading for a control that carries a label or identifier, in one run for a
# fifth of them. Those are asked once more, together, with the contradiction pointed out.
RETRY_NOTE = (
    "Every element below carries a label, an identifier, class words, a link target or a named container, so each "
    "one is nameable. Name every one.\n\n"
)
TIMEOUT_SECONDS = 90
MAX_OUTPUT_TOKENS = 4000
_PAGE_SUFFIX = re.compile(r" on (?:page \S+|an unknown page)$")
# A sentence identifies its control when it carries a label, class words, an identifier, a link target or a named
# container; a landmark role alone ("inside a dialog") does not. Without identity, "Submit form" on two pages is
# two forms, so each page keeps its own reading.
_IDENTITY_MARKERS = re.compile(
    r'labeled "|styled as |identified as |linking to |inside (?!a dialog\b|a menu\b|the navigation\b|a tab list\b|a toolbar\b)'
)

SYSTEM_PROMPT = """You read descriptions of elements that people interact with in a web app, and you name what the person is doing.

Each numbered line is one element: the interaction (Click, Change, Submit), the kind of element, its label, an identifier from a data attribute, what it sits inside (a named container, or a dialog, menu or navigation), a link target, and the page path with ids replaced by placeholders.

For every numbered line return one item with the same index:
- intent: one short sentence in the imperative that says what the person does, using the app's own words from the label, identifier and path. Example: "Skip forward in a session recording".
- event_name: a snake_case name a product analyst would give the event, object first and verb in the past tense, such as replay_skipped_forward or feature_flag_saved. No ids, numbers or page placeholders.
- nameable: false when the line does not say what the element is, such as an unlabeled button, a layout div or an unnamed input. Leave intent and event_name empty for those.

Rules:
- Name the action the element performs, not an outcome you cannot see. Clicking a button labeled Save is saving, not a successful save.
- The same control reached through different child elements, or the same control on two pages, gets the same event_name.
- A navigation link is named by where it leads, such as dashboards_opened, not by the page it sits on.
- Choices within one control, such as a date range, a tab or a filter preset, share one event_name. The choice is a property of the event, not part of its name.
- A form field is named by what it collects, such as login_email_entered, not by its technical id.
- The message may list event names already in use, each with the element that earned it. Reuse a name only when the element matches that example: the same label, identifier or link target, possibly on another page. A different label, identifier or link target is a different action and gets its own name, even inside the same product area: links to Dashboards and to Web analytics are two events, and a password field and a verification code field are two events. When no listed example matches, invent a new name; the list is never a reason to leave an element unnamed."""


class _Interpretation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    intent: str
    event_name: str
    nameable: bool


class _InterpretationBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[_Interpretation]


RESPONSE_FORMAT: ResponseFormatJSONSchema = {
    "type": "json_schema",
    "json_schema": {
        "name": "signature_interpretations",
        "strict": True,
        "schema": _InterpretationBatch.model_json_schema(),
    },
}


def normalize_event_name(name: str) -> str:
    """Lowercase snake_case with single underscores, whatever casing or punctuation the model used."""
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", name.strip().lower())).strip("_")


def control_key(sentence: str) -> str:
    """The sentence without its page, which is the same for one control wherever it appears; the whole sentence
    when nothing but the page tells the control apart."""
    without_page = _PAGE_SUFFIX.sub("", sentence)
    return without_page if _IDENTITY_MARKERS.search(without_page) else sentence


def interpret_signatures(
    team_id: int, signatures: list[InteractionSignature], client: OpenAI | None = None
) -> list[SignatureInterpretation]:
    """One interpretation per signature, in the order given."""
    if not signatures:
        return []
    llm = client or build_openai_client(
        "product_analytics",
        ai_product=AI_PRODUCT,
        properties={"team_id": str(team_id)},
        distinct_id=team_distinct_id(team_id),
    )
    return interpret_sentences(llm, team_id, [render_signature(signature) for signature in signatures])


def interpret_sentences(llm: OpenAI, team_id: int, sentences: list[str]) -> list[SignatureInterpretation]:
    """One model reading per distinct control, handed to every sentence of that control, in the order given."""
    first_sentence: dict[str, str] = {}
    for sentence in sentences:
        first_sentence.setdefault(control_key(sentence), sentence)
    distinct = list(first_sentence.values())
    readings: dict[str, SignatureInterpretation] = {}
    vocabulary: Counter[str] = Counter()
    examples: dict[str, str] = {}

    def read(pool: ThreadPoolExecutor, pending: list[str], note: str) -> None:
        batches = [pending[start : start + BATCH_SIZE] for start in range(0, len(pending), BATCH_SIZE)]
        # The first batch holds the most clicked controls and runs alone, so every later batch starts from its names.
        waves = [batches[:1]] + [
            batches[start : start + INTERPRET_CONCURRENCY] for start in range(1, len(batches), INTERPRET_CONCURRENCY)
        ]
        for wave in waves:
            hint = note + _vocabulary_hint(vocabulary, examples)
            # Results are taken in batch order, so a run's names do not depend on which call answers first.
            for items in pool.map(partial(_interpret_batch, llm, team_id, vocabulary_hint=hint), wave):
                for item in items:
                    readings[control_key(item.sentence)] = item
                    if item.nameable:
                        vocabulary[item.event_name] += 1
                        examples.setdefault(item.event_name, control_key(item.sentence))

    with ThreadPoolExecutor(max_workers=INTERPRET_CONCURRENCY) as pool:
        read(pool, distinct, "")
        refused = [
            first_sentence[key]
            for key, reading in readings.items()
            if not reading.nameable and _IDENTITY_MARKERS.search(key)
        ]
        read(pool, refused, RETRY_NOTE)
    return [replace(readings[control_key(sentence)], sentence=sentence) for sentence in sentences]


def _vocabulary_hint(vocabulary: Counter[str], examples: dict[str, str]) -> str:
    if not vocabulary:
        return ""
    lines = "\n".join(f"- {name}: {examples[name]}" for name, _ in vocabulary.most_common(MAX_VOCABULARY))
    return (
        "Event names already in use, each with the element that earned it. Reuse a name only for an element that "
        f"matches its example, otherwise invent a new name:\n{lines}\n\n"
    )


def _interpret_batch(
    llm: OpenAI, team_id: int, sentences: list[str], vocabulary_hint: str
) -> list[SignatureInterpretation]:
    numbered = "\n".join(f"{index}. {sentence}" for index, sentence in enumerate(sentences))
    messages: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"{vocabulary_hint}Elements:\n{numbered}"},
    ]
    response = llm.with_options(max_retries=1).chat.completions.create(
        model=MODEL,
        messages=messages,
        user=team_distinct_id(team_id),
        timeout=TIMEOUT_SECONDS,
        max_completion_tokens=MAX_OUTPUT_TOKENS,
        response_format=RESPONSE_FORMAT,
    )
    parsed = _InterpretationBatch.model_validate_json(response.choices[0].message.content or "")
    by_index = {item.index: item for item in parsed.items}
    missing = [index for index in range(len(sentences)) if index not in by_index]
    if missing:
        raise ValueError(f"The model returned no interpretation for signatures {missing}")
    return [_to_contract(sentence, by_index[index]) for index, sentence in enumerate(sentences)]


def _to_contract(sentence: str, item: _Interpretation) -> SignatureInterpretation:
    event_name = normalize_event_name(item.event_name)
    # A model that says nameable and then leaves the name blank has not named anything.
    if not item.nameable or not event_name:
        return SignatureInterpretation(sentence=sentence, intent="", event_name="", nameable=False)
    return SignatureInterpretation(sentence=sentence, intent=item.intent.strip(), event_name=event_name, nameable=True)
