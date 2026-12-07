"""
Keep approved events counting after the app changes.

An approved event counts through its Action steps. When a redesign gives a control a new identifier or moves a
link into a new menu, no step matches the new element and the event silently stops counting it. This module finds
the signatures no approved step matches, shortlists the approved events closest in meaning, and has the model
confirm the match against the event's own examples. A confirmed signature gets a step appended to its event's
Action. A signature that two events claim, or that no step can match without matching another control, goes to
review instead, because a wrong step corrupts a metric that people already rely on.
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from openai import OpenAI
from openai.types.chat import ChatCompletionMessageParam
from openai.types.shared_params import ResponseFormatJSONSchema
from pydantic import BaseModel, ConfigDict

from posthog.dataclasses import frozen
from posthog.llm.gateway_client import team_distinct_id

from ..facade.contracts import (
    ApprovedEvent,
    ClusterLabel,
    InteractionSignature,
    MaintenanceMatch,
    ProposedActionStep,
    SignatureInterpretation,
)
from .actions import SignatureIndex, propose_action
from .clustering import Embedder, embed_texts, reading_text
from .interpretation import MODEL
from .labeling import CHANGE_EVENT_TYPES

# Cosine distance between readings below which an approved event is worth asking about. Wider than the clustering
# threshold, because the model confirms every candidate before a step is written.
MATCH_DISTANCE = 0.30
CANDIDATE_EVENTS = 3
# When two approved events both claim a signature, the nearer one takes it only if it is this much nearer.
CONTEST_MARGIN = 0.05
CANDIDATES_PER_CALL = 20
EXAMPLES_SHOWN = 8
CHECK_CONCURRENCY = 8
TIMEOUT_SECONDS = 60
MAX_OUTPUT_TOKENS = 2000

MATCH_PROMPT = """You keep product analytics events counting after a web app changes.

You get one approved event, with examples of the interactions it was built from, and new interactions that the event's matching rules do not catch. For each new interaction, decide whether a product analyst would count it as this same event.

It is the same event when it is:
- the same control in another place or with a new look: the same label, identifier or link target, on another page or in another container;
- another choice within the same control, such as another preset of the same date filter;
- a different control that does the same thing to the same object, such as another link to the same page.

It is a different event when it acts on a different thing or is a different step:
- the button that opens a dialog against the button inside it that confirms;
- the same kind of control on a different thing, such as closing another dialog or picking a tab in another tab bar;
- a link that leads somewhere else, such as an overview page that lists several products against one of those products;
- a step in a different flow, such as a product tour against a setup wizard, even when both buttons say Next.

When unsure, answer false: a missed match goes to a reviewer, a wrong one corrupts a metric people already use.

Return one entry per new interaction, with its index: same_event, and a short reason."""


class _Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    same_event: bool
    reason: str


class _MatchCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interactions: list[_Decision]


MATCH_FORMAT: ResponseFormatJSONSchema = {
    "type": "json_schema",
    "json_schema": {"name": "match_check", "strict": True, "schema": _MatchCheck.model_json_schema()},
}


def unseen_signatures(signatures: list[InteractionSignature], approved: list[ApprovedEvent]) -> list[int]:
    """Signatures that no step of any approved event matches."""
    known = SignatureIndex(signatures)
    matched = {match for event in approved for step in event.steps for match in known.matching(step)}
    return [index for index in range(len(signatures)) if index not in matched]


def candidate_events(
    candidates: list[int],
    interpretations: list[SignatureInterpretation],
    approved: list[ApprovedEvent],
    embedder: Embedder,
) -> dict[int, list[tuple[int, float]]]:
    """For each approved event, the signatures whose reading is close to one of its examples, with the distance."""
    readable = [index for index in candidates if interpretations[index].nameable]
    example_owner = [
        (position, example.reading)
        for position, event in enumerate(approved)
        for example in event.examples
        if example.reading.nameable
    ]
    if not readable or not example_owner:
        return {}
    unseen_vectors, unseen_rows = embed_texts([reading_text(interpretations[index]) for index in readable], embedder)
    example_vectors, example_rows = embed_texts([reading_text(example) for _, example in example_owner], embedder)
    if not unseen_rows or not example_rows:
        return {}
    similarity = _normalized(unseen_vectors) @ _normalized(example_vectors).T
    owners = np.array([example_owner[row][0] for row in example_rows])
    shortlist: defaultdict[int, list[tuple[int, float]]] = defaultdict(list)
    for row, unseen_row in enumerate(unseen_rows):
        closest: dict[int, float] = {}
        for column, owner in enumerate(owners):
            distance = 1.0 - float(similarity[row, column])
            closest[int(owner)] = min(distance, closest.get(int(owner), distance))
        nearest = sorted((distance, owner) for owner, distance in closest.items() if distance <= MATCH_DISTANCE)
        for distance, owner in nearest[:CANDIDATE_EVENTS]:
            shortlist[owner].append((readable[unseen_row], distance))
    return dict(shortlist)


def _normalized(vectors: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.where(norms == 0, 1.0, norms)


def maintain_events(
    llm: OpenAI,
    team_id: int,
    approved: list[ApprovedEvent],
    signatures: list[InteractionSignature],
    interpretations: list[SignatureInterpretation],
    embedder: Embedder,
    data_attributes: list[str],
) -> list[MaintenanceMatch]:
    """Matches of unseen signatures to approved events: a step to append, or a reason the match needs review."""
    shortlist = {
        event: [
            item
            for item in candidates
            if _same_kind(approved[event], signatures[item[0]]) and _link_fits(approved[event], signatures[item[0]])
        ]
        for event, candidates in candidate_events(
            unseen_signatures(signatures, approved), interpretations, approved, embedder
        ).items()
    }
    jobs = [
        (event, batch)
        for event, candidates in shortlist.items()
        for batch in _batches(sorted(candidates, key=lambda item: -signatures[item[0]].clicks))
    ]
    with ThreadPoolExecutor(max_workers=CHECK_CONCURRENCY) as pool:
        decided = list(
            pool.map(lambda job: _check(llm, team_id, approved[job[0]], job[1], signatures, interpretations), jobs)
        )
    confirmed: defaultdict[int, dict[int, tuple[float, str]]] = defaultdict(dict)
    claims: defaultdict[int, list[int]] = defaultdict(list)
    for (event, _), decisions in zip(jobs, decided):
        for decision in decisions:
            if decision.same_event:
                confirmed[event][decision.index] = (decision.distance, decision.reason)
                claims[decision.index].append(event)

    winner = {index: _nearest_clear(index, events, confirmed) for index, events in claims.items()}
    matches: list[MaintenanceMatch] = []
    for event, found in confirmed.items():
        contested = {index for index in found if winner[index] != event}
        settled = [index for index in found if index not in contested]
        steps_by_member = _steps_for(event, settled, approved, signatures, data_attributes)
        for index, (distance, reason) in sorted(found.items()):
            if index in contested:
                if winner[index] is None:
                    matches.append(
                        MaintenanceMatch(event, index, distance, None, "Another approved event claims it as closely.")
                    )
                continue
            elif index in steps_by_member:
                matches.append(MaintenanceMatch(event, index, distance, steps_by_member[index], reason))
            else:
                matches.append(
                    MaintenanceMatch(event, index, distance, None, "No step matches it without another control.")
                )
    return sorted(matches, key=lambda match: (match.event, match.signature))


def _nearest_clear(index: int, events: list[int], confirmed: dict[int, dict[int, tuple[float, str]]]) -> int | None:
    """The claiming event nearest to the signature, or None when another claim is about as near."""
    ranked = sorted(events, key=lambda event: confirmed[event][index][0])
    if len(ranked) == 1:
        return ranked[0]
    if confirmed[ranked[1]][index][0] - confirmed[ranked[0]][index][0] >= CONTEST_MARGIN:
        return ranked[0]
    return None


def _link_fits(event: ApprovedEvent, signature: InteractionSignature) -> bool:
    """Whether a link shares a target or a label with one of the event's own links.

    A redesign moves a link into a new menu or gives it a new label, rarely both. A link that shares neither with
    the event's links most often leads somewhere else, such as an overview page that lists the event's product.
    """
    links = [example.signature for example in event.examples if example.signature.href]
    if not signature.href or not links:
        return True
    return any(
        link.href == signature.href or (link.label and link.label.casefold() == signature.label.casefold())
        for link in links
    )


def _same_kind(event: ApprovedEvent, signature: InteractionSignature) -> bool:
    """Whether the signature is a change when the event counts changes, and a click or submit when it counts those.

    A click into a field and the change it leads to are two autocapture events for one use, so an event that counted
    both would count every use twice.
    """
    return any(
        (step.event_type in CHANGE_EVENT_TYPES) == (signature.event_type in CHANGE_EVENT_TYPES) for step in event.steps
    )


def _batches(candidates: list[tuple[int, float]]) -> list[list[tuple[int, float]]]:
    return [candidates[start : start + CANDIDATES_PER_CALL] for start in range(0, len(candidates), CANDIDATES_PER_CALL)]


def _steps_for(
    event: int,
    settled: list[int],
    approved: list[ApprovedEvent],
    signatures: list[InteractionSignature],
    data_attributes: list[str],
) -> dict[int, ProposedActionStep]:
    """A step per settled signature that matches it and no signature outside this event."""
    if not settled:
        return {}
    known = SignatureIndex(signatures)
    # Signatures the event already counts are its own, so a new step may match them too.
    already = {match for step in approved[event].steps for match in known.matching(step)}
    label = ClusterLabel(
        name=approved[event].name,
        description=approved[event].description,
        justification="",
        confidence=1.0,
        members=sorted(set(settled) | already),
        rejected=[],
    )
    action = propose_action(label, signatures, data_attributes, known)
    return {index: step for step in action.steps for index in step.members if index in settled}


@frozen
class _SignatureCheck:
    """The model's answer on whether one unseen signature belongs to an approved event."""

    index: int
    distance: float
    same_event: bool
    reason: str


def _check(
    llm: OpenAI,
    team_id: int,
    event: ApprovedEvent,
    batch: list[tuple[int, float]],
    signatures: list[InteractionSignature],
    interpretations: list[SignatureInterpretation],
) -> list[_SignatureCheck]:
    examples = "\n".join(f"- {example.reading.sentence}" for example in event.examples[:EXAMPLES_SHOWN])
    lines = []
    for position, (index, _) in enumerate(batch):
        item = interpretations[index]
        lines.append(
            f"{position}. [{signatures[index].clicks:,} clicks] {item.sentence} -> {item.event_name} ({item.intent})"
        )
    messages: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": MATCH_PROMPT},
        {
            "role": "user",
            "content": f"Event: {event.name}\n{event.description}\nBuilt from:\n{examples}\n"
            + "New interactions:\n"
            + "\n".join(lines),
        },
    ]
    response = llm.with_options(max_retries=1).chat.completions.create(
        model=MODEL,
        messages=messages,
        user=team_distinct_id(team_id),
        timeout=TIMEOUT_SECONDS,
        max_completion_tokens=MAX_OUTPUT_TOKENS,
        response_format=MATCH_FORMAT,
    )
    parsed = _MatchCheck.model_validate_json(response.choices[0].message.content or "")
    decisions = {decision.index: decision for decision in parsed.interactions}
    # A missing decision counts as a no, the cautious answer for a step that would change an approved event.
    return [
        _SignatureCheck(
            index=index,
            distance=distance,
            same_event=bool(decisions.get(position) and decisions[position].same_event),
            reason=decisions[position].reason.strip() if position in decisions else "",
        )
        for position, (index, distance) in enumerate(batch)
    ]
