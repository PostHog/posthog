"""
Name each cluster as one event, and justify the merge member by member.

A cluster is the pipeline's claim that several signatures are one action. The model checks that claim
against every member, so a wrong merge is split before anyone sees it, and writes the name and the
description a reviewer approves or edits.
"""

from __future__ import annotations

from openai import OpenAI
from openai.types.chat import ChatCompletionMessageParam
from openai.types.shared_params import ResponseFormatJSONSchema
from pydantic import BaseModel, ConfigDict

from posthog.llm.gateway_client import build_openai_client, team_distinct_id

from ..facade.contracts import (
    ClusterLabel,
    InteractionSignature,
    MemberVerdict,
    SignatureCluster,
    SignatureInterpretation,
)
from .interpretation import AI_PRODUCT, MODEL, normalize_event_name

TIMEOUT_SECONDS = 60
MAX_OUTPUT_TOKENS = 2000
# A single signature is not a merge: its interpretation already is the event, so no call is spent on it.
SINGLETON_CONFIDENCE = 0.5

SYSTEM_PROMPT = """You name product analytics events for a web app.

You get a group of UI interactions that a pipeline believes are one action: the same control reached through different elements or pages, or different controls that do the same thing. Each member has the element description, the name a first pass gave it, and how often it was used.

Decide for every member whether it belongs: a product analyst would count it as the same event as the others. Reject a member rather than widen the event to fit it. Then describe the event:
- name: snake_case, object first and verb in the past tense, such as replay_skipped_forward. Prefer a name a member already carries when it fits every accepted member. No ids, numbers or page placeholders.
- description: one sentence that tells a reviewer what a person did, in the app's own words.
- justification: one or two sentences on why the accepted members are one action.
- confidence: from 0 to 1, how likely a reviewer approves this event unchanged.

Rules:
- Name the action, not an outcome you cannot see.
- Choices within one control, such as a date range or a tab, are one event; the choice is a property, not part of the name.
- A navigation link is named by where it leads.
- Return one verdict per member, with the member's index."""


class _Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    belongs: bool
    reason: str


class _Label(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str
    justification: str
    confidence: float
    members: list[_Verdict]


RESPONSE_FORMAT: ResponseFormatJSONSchema = {
    "type": "json_schema",
    "json_schema": {"name": "cluster_label", "strict": True, "schema": _Label.model_json_schema()},
}


def label_clusters(
    team_id: int,
    clusters: list[SignatureCluster],
    signatures: list[InteractionSignature],
    interpretations: list[SignatureInterpretation],
    client: OpenAI | None = None,
) -> list[ClusterLabel]:
    """One label per cluster, in the order given."""
    llm: OpenAI | None = client
    labels: list[ClusterLabel] = []
    for cluster in clusters:
        if len(cluster.members) == 1:
            labels.append(_singleton_label(cluster, interpretations))
            continue
        if llm is None:
            llm = build_openai_client(
                "product_analytics",
                ai_product=AI_PRODUCT,
                properties={"team_id": str(team_id)},
                distinct_id=team_distinct_id(team_id),
            )
        labels.append(_label_cluster(llm, team_id, cluster, signatures, interpretations))
    return labels


def _singleton_label(cluster: SignatureCluster, interpretations: list[SignatureInterpretation]) -> ClusterLabel:
    item = interpretations[cluster.members[0]]
    return ClusterLabel(
        name=item.event_name,
        description=item.intent,
        justification="One signature, no merge to justify.",
        confidence=SINGLETON_CONFIDENCE,
        members=list(cluster.members),
        rejected=[],
    )


def _label_cluster(
    llm: OpenAI,
    team_id: int,
    cluster: SignatureCluster,
    signatures: list[InteractionSignature],
    interpretations: list[SignatureInterpretation],
) -> ClusterLabel:
    lines = []
    for position, index in enumerate(cluster.members):
        signature, item = signatures[index], interpretations[index]
        lines.append(f"{position}. [{signature.clicks:,} clicks] {item.sentence} -> {item.event_name} ({item.intent})")
    messages: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "Members:\n" + "\n".join(lines)},
    ]
    response = llm.with_options(max_retries=1).chat.completions.create(
        model=MODEL,
        messages=messages,
        user=team_distinct_id(team_id),
        timeout=TIMEOUT_SECONDS,
        max_completion_tokens=MAX_OUTPUT_TOKENS,
        response_format=RESPONSE_FORMAT,
    )
    parsed = _Label.model_validate_json(response.choices[0].message.content or "")
    verdicts = {verdict.index: verdict for verdict in parsed.members}
    missing = [position for position in range(len(cluster.members)) if position not in verdicts]
    if missing:
        raise ValueError(f"The model returned no verdict for cluster members {missing}")

    accepted = [index for position, index in enumerate(cluster.members) if verdicts[position].belongs]
    rejected = [
        MemberVerdict(index=index, belongs=False, reason=verdicts[position].reason.strip())
        for position, index in enumerate(cluster.members)
        if not verdicts[position].belongs
    ]
    return ClusterLabel(
        name=normalize_event_name(parsed.name),
        description=parsed.description.strip(),
        justification=parsed.justification.strip(),
        confidence=min(max(parsed.confidence, 0.0), 1.0),
        members=accepted,
        rejected=rejected,
    )
