"""
Name each cluster as one event, and justify the merge member by member.

A cluster is the pipeline's claim that several signatures are one action. The model checks that claim
against every member, so a wrong merge is split before anyone sees it, and writes the name and the
description a reviewer approves or edits.

Each cluster is named on its own, so two clusters can come back with the same name. A reviewer would
then approve one event that nobody checked as one action, so every name that several clusters share is
checked once more across those clusters.

A click into a field and a change to it fire two autocapture events for one use. An event that held both
would count every use twice, so changes never share an event with clicks or submits.

A control whose label is a value, such as a date picker showing the current range, reads like one of its
own options. Only its identifier says which control it is, so it never shares an event with another.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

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
# Enough members to show what a group is without letting one large group crowd out the others.
MEMBERS_SHOWN_PER_GROUP = 8
CHANGE_EVENT_TYPES = ("change", "value_changed")
FORM_CONTROL_TAGS = ("input", "textarea", "select")
# A name ending in one of these already describes a change, so the change side keeps it.
CHANGE_VERBS = ("entered", "changed", "edited", "typed", "updated", "filled", "selected", "toggled", "set")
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


NAME_CHECK_PROMPT = """You check product analytics events for a web app before a reviewer sees them.

Several groups of UI interactions came back with the same event name. Each group on its own is one action. Group 0 is the most used. For every other group, decide whether it is the same action as group 0.

A group is the same action as group 0 when it is:
- the same control in another place: the same label, identifier or link target on another page or in another container;
- another choice within the same control, such as another preset of the same date filter or another tab of the same tab bar;
- a different control that does the same thing to the same object, such as another link to the same page, or the submit of the form a Save button saves.

A group is a different action when it acts on a different thing or is a different step, such as a Filters button on a report against a Filters button on a list, or the button that opens a dialog against the button inside it that confirms.

Return one entry per group, with the group's index: same_as_first (true for group 0), and for a group that is a different action a distinct name that says how it differs, otherwise an empty name. Names: snake_case, object first and verb in the past tense. No ids, numbers or page placeholders."""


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


class _GroupDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    same_as_first: bool
    name: str


class _NameCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    groups: list[_GroupDecision]


NAME_CHECK_FORMAT: ResponseFormatJSONSchema = {
    "type": "json_schema",
    "json_schema": {"name": "name_check", "strict": True, "schema": _NameCheck.model_json_schema()},
}


def label_clusters(
    team_id: int,
    clusters: list[SignatureCluster],
    signatures: list[InteractionSignature],
    interpretations: list[SignatureInterpretation],
    client: OpenAI | None = None,
) -> list[ClusterLabel]:
    """One label per cluster, in the order given, with no name shared by two clusters unchecked."""
    llm: OpenAI | None = client

    def gateway() -> OpenAI:
        nonlocal llm
        if llm is None:
            llm = build_openai_client(
                "product_analytics",
                ai_product=AI_PRODUCT,
                properties={"team_id": str(team_id)},
                distinct_id=team_distinct_id(team_id),
            )
        return llm

    labels = [
        _singleton_label(cluster, interpretations)
        if len(cluster.members) == 1
        else _label_cluster(gateway(), team_id, cluster, signatures, interpretations)
        for cluster in clusters
    ]
    checked = check_shared_names(gateway, team_id, labels, signatures, interpretations)
    return keep_changes_apart(keep_value_controls_apart(checked, signatures), signatures)


def keep_value_controls_apart(labels: list[ClusterLabel], signatures: list[InteractionSignature]) -> list[ClusterLabel]:
    """Labels split so that a control whose label is a value has an event of its own, named after its identifier."""
    split: list[ClusterLabel] = []
    for label in labels:
        groups: dict[str, list[int]] = {}
        for index in label.members:
            groups.setdefault(_value_control(signatures[index]), []).append(index)
        if len(groups) < 2:
            split.append(label)
            continue
        for control, members in groups.items():
            split.append(replace(label, members=members, rejected=[] if control else label.rejected))

    controls_by_name: dict[str, set[str]] = {}
    for label in split:
        if label.name and label.members:
            controls_by_name.setdefault(label.name, set()).add(_value_control(signatures[label.members[0]]))
    apart: list[ClusterLabel] = []
    for label in split:
        control = _value_control(signatures[label.members[0]]) if label.members else ""
        if not control or len(controls_by_name.get(label.name, set())) < 2:
            apart.append(label)
            continue
        verb = "changed" if _is_change(signatures[label.members[0]]) else "clicked"
        apart.append(replace(label, name=f"{normalize_event_name(control)}_{verb}"))
    return apart


def _value_control(signature: InteractionSignature) -> str:
    """The identifier of a control whose label is a value, empty for every other signature."""
    return signature.data_attr if signature.label_is_value and signature.data_attr else ""


def keep_changes_apart(labels: list[ClusterLabel], signatures: list[InteractionSignature]) -> list[ClusterLabel]:
    """Labels split so that no event name covers both changes and other interactions."""
    split: list[ClusterLabel] = []
    for label in labels:
        changes = [index for index in label.members if _is_change(signatures[index])]
        others = [index for index in label.members if not _is_change(signatures[index])]
        if changes and others:
            split.append(replace(label, members=others))
            split.append(replace(label, members=changes, rejected=[]))
        else:
            split.append(label)

    families_by_name: dict[str, set[bool]] = {}
    for label in split:
        if label.name and label.members:
            families_by_name.setdefault(label.name, set()).add(_is_change(signatures[label.members[0]]))
    apart: list[ClusterLabel] = []
    for label in split:
        if not label.members or len(families_by_name.get(label.name, set())) < 2:
            apart.append(label)
            continue
        is_change = _is_change(signatures[label.members[0]])
        change_side_keeps = label.name.rsplit("_", 1)[-1] in CHANGE_VERBS
        if is_change == change_side_keeps:
            apart.append(label)
            continue
        form_control = signatures[label.members[0]].target_tag in FORM_CONTROL_TAGS
        apart.append(replace(label, name=_apart_name(label.name, is_change, form_control)))
    return apart


def _is_change(signature: InteractionSignature) -> bool:
    return signature.event_type in CHANGE_EVENT_TYPES


def _apart_name(name: str, is_change: bool, form_control: bool) -> str:
    head, _, verb = name.rpartition("_")
    base = head if head and verb.endswith("ed") else name
    if is_change:
        return f"{base}_changed"
    return f"{base}_focused" if form_control else f"{base}_clicked"


def check_shared_names(
    gateway: Callable[[], OpenAI],
    team_id: int,
    labels: list[ClusterLabel],
    signatures: list[InteractionSignature],
    interpretations: list[SignatureInterpretation],
) -> list[ClusterLabel]:
    """Labels whose name another label also carries, renamed apart unless the model finds them one action."""
    positions_by_name: dict[str, list[int]] = {}
    for position, label in enumerate(labels):
        if label.name and label.members:
            positions_by_name.setdefault(label.name, []).append(position)
    checked = list(labels)
    for positions in positions_by_name.values():
        if len(positions) < 2:
            continue
        names = _check_one_name(gateway(), team_id, [labels[p] for p in positions], signatures, interpretations)
        for position, name in zip(positions, names):
            checked[position] = replace(labels[position], name=name)
    return checked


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


def _check_one_name(
    llm: OpenAI,
    team_id: int,
    groups: list[ClusterLabel],
    signatures: list[InteractionSignature],
    interpretations: list[SignatureInterpretation],
) -> list[str]:
    # A same-or-different flag per group rather than a fresh name per group: fresh names tend to carry the
    # choice ("..._last_7_days") and split the presets of one control into separate events.
    shared = groups[0].name
    clicks = [sum(signatures[index].clicks for index in group.members) for group in groups]
    order = sorted(range(len(groups)), key=lambda position: -clicks[position])
    blocks = []
    for shown, position in enumerate(order):
        group = groups[position]
        lines = [
            f"  - [{signatures[index].clicks:,} clicks] {interpretations[index].sentence}"
            for index in sorted(group.members, key=lambda index: -signatures[index].clicks)[:MEMBERS_SHOWN_PER_GROUP]
        ]
        blocks.append(f"{shown}. {group.description}\n" + "\n".join(lines))
    messages: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": NAME_CHECK_PROMPT},
        {"role": "user", "content": f"Shared name: {shared}\nGroups:\n" + "\n".join(blocks)},
    ]
    response = llm.with_options(max_retries=1).chat.completions.create(
        model=MODEL,
        messages=messages,
        user=team_distinct_id(team_id),
        timeout=TIMEOUT_SECONDS,
        max_completion_tokens=MAX_OUTPUT_TOKENS,
        response_format=NAME_CHECK_FORMAT,
    )
    parsed = _NameCheck.model_validate_json(response.choices[0].message.content or "")
    decisions = {decision.index: decision for decision in parsed.groups}
    missing = [shown for shown in range(len(groups)) if shown not in decisions]
    if missing:
        raise ValueError(f"The model returned no decision for groups {missing}")
    names = [shared] * len(groups)
    for shown, position in enumerate(order[1:], start=1):
        decision = decisions[shown]
        if not decision.same_as_first:
            # A split without a name keeps the shared one, which is no worse than before the check.
            names[position] = normalize_event_name(decision.name) or shared
    return names
