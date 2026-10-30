"""
One model reading per signature: the intent behind the interaction and a candidate event name.

The rendered sentence describes the DOM. Embedding it would group signatures by page and markup
vocabulary rather than by what the person meant to do, so the model restates each one as an intent
first and the pipeline embeds that. The sentence stays as the evidence a reviewer checks.
"""

from __future__ import annotations

import re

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
TIMEOUT_SECONDS = 90
MAX_OUTPUT_TOKENS = 4000

SYSTEM_PROMPT = """You read descriptions of elements that people interact with in a web app, and you name what the person is doing.

Each numbered line is one element: the interaction (Click, Change, Submit), the kind of element, its label, an identifier from a data attribute, a link target, and the page path with ids replaced by placeholders.

For every numbered line return one item with the same index:
- intent: one short sentence in the imperative that says what the person does, using the app's own words from the label, identifier and path. Example: "Skip forward in a session recording".
- event_name: a snake_case name a product analyst would give the event, object first and verb in the past tense, such as replay_skipped_forward or feature_flag_saved. No ids, numbers or page placeholders.
- nameable: false when the line does not say what the element is, such as an unlabeled button, a layout div or an unnamed input. Leave intent and event_name empty for those.

Rules:
- Name the action the element performs, not an outcome you cannot see. Clicking a button labeled Save is saving, not a successful save.
- The same control reached through different child elements, or the same control on two pages, gets the same event_name.
- A navigation link is named by where it leads, such as dashboards_opened, not by the page it sits on.
- Choices within one control, such as a date range, a tab or a filter preset, share one event_name. The choice is a property of the event, not part of its name.
- A form field is named by what it collects, such as login_email_entered, not by its technical id."""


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
    sentences = [render_signature(signature) for signature in signatures]
    interpretations: list[SignatureInterpretation] = []
    for start in range(0, len(sentences), BATCH_SIZE):
        interpretations.extend(_interpret_batch(llm, team_id, sentences[start : start + BATCH_SIZE]))
    return interpretations


def _interpret_batch(llm: OpenAI, team_id: int, sentences: list[str]) -> list[SignatureInterpretation]:
    numbered = "\n".join(f"{index}. {sentence}" for index, sentence in enumerate(sentences))
    messages: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Elements:\n{numbered}"},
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
    if not item.nameable:
        return SignatureInterpretation(sentence=sentence, intent="", event_name="", nameable=False)
    return SignatureInterpretation(
        sentence=sentence,
        intent=item.intent.strip(),
        event_name=normalize_event_name(item.event_name),
        nameable=True,
    )
