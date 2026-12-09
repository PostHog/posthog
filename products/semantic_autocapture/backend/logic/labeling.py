"""
Name each cluster as one event, and justify the merge member by member.

A cluster is the pipeline's claim that several signatures are one action. The model checks that claim
against every member, so a wrong merge is split before anyone sees it, and writes the name and the
description a reviewer approves or edits.

Each cluster is named on its own, so two clusters can come back with the same name. A reviewer would
then approve one event that nobody checked as one action, so every name that several clusters share is
checked once more across those clusters.

The reverse also happens: one action can come back under two names, such as a nav link and a back link
to the same list. Pairs of events that share a link target, an identifier or a label are checked the same
way, and a confirmed pair becomes one event under the more used name. Only a short list of pairs is
checked, because a wrong merge corrupts a metric and a missed one only leaves an action under two names.

A click into a field and a change to it fire two autocapture events for one use. An event that held both
would count every use twice, so changes never share an event with clicks or submits.

A control whose label is a value, such as a date picker showing the current range, reads like one of its
own options. Only its identifier says which control it is, so it never shares an event with another.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import combinations
from typing import Literal

from openai import OpenAI
from openai.types.chat import ChatCompletionMessageParam
from openai.types.shared_params import ResponseFormatJSONSchema
from pydantic import BaseModel, ConfigDict

from posthog.dataclasses import frozen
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
LABEL_CONCURRENCY = 8
# A label or identifier that more events carry than this is a generic control, such as the More button of
# every table, so sharing it says nothing about two events being one action.
MAX_EVENTS_PER_KEY = 3
# Each merge check is a model call, so only the strongest pairs are checked.
MAX_MERGE_PAIRS = 40
MAX_CANDIDATES_PER_CHECK = 5
MERGE_EVIDENCE_WEIGHTS = {"href": 3, "control": 2, "name": 2, "label": 1, "object": 1}
NAME_EVIDENCE = frozenset({"name", "object"})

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


SAME_ACTION_CRITERIA = """A group is the same action as group 0 when it is:
- the same control in another place: the same label, identifier or link target on another page or in another container;
- another choice within the same control, such as another preset of the same date filter or another tab of the same tab bar;
- a different control that does the same thing to the same object, such as another link to the same page, or the submit of the form a Save button saves.

A group is a different action when it acts on a different thing or is a different step, such as a Filters button on a report against a Filters button on a list, or the button that opens a dialog against the button inside it that confirms."""


NAME_CHECK_PROMPT = f"""You check product analytics events for a web app before a reviewer sees them.

Several groups of UI interactions came back with the same event name. Each group on its own is one action. Group 0 is the most used. For every other group, decide whether it is the same action as group 0.

{SAME_ACTION_CRITERIA}

Return one entry per group, with the group's index: same_as_first (true for group 0), and for a group that is a different action a distinct name that says how it differs, otherwise an empty name. Names: snake_case, object first and verb in the past tense. No ids, numbers or page placeholders."""


MERGE_CHECK_PROMPT = f"""You check product analytics events for a web app before a reviewer sees them.

Each group is an event that was named on its own, shown with its name, its description and the interactions it counts. The groups share a link target, an identifier or a label. Group 0 is the most used. For every other group, decide whether it is the same action as group 0, so that a product analyst would count both under one event.

{SAME_ACTION_CRITERIA}

Shared words or a shared label or identifier alone do not make one action. These are different actions:
- the same kind of control on a different thing: Save on a feature flag against Save on an insight, the More button of two different tables, the close button of two different dialogs;
- a step in a different flow: Next in a product tour against Next in a setup wizard, or the password field of a login against the one of an invite sign-up;
- a link that leads somewhere else: an overview page that lists several products against one of those products;
- a choice that names a page against a link to that page: picking Product analytics in an onboarding step against opening Product analytics;
- a control that does something else on the way: Dismiss on a notice that links to a page against a link that opens the page.

A link is the same action as another link only when both lead to the same page.

Judge group 0 by its name and description: a member of group 0 that does not fit them is no reason to merge another group into it. Answer true only when every interaction a group shows is the same action as group 0.

When unsure, answer false: a missed merge leaves one action under two names, a wrong merge corrupts a metric.

Return one entry per group, with the group's index: a short reason, then same_as_first (true for group 0)."""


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


class _MergeDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    reason: str
    same_as_first: bool


class _MergeCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    groups: list[_MergeDecision]


MERGE_CHECK_FORMAT: ResponseFormatJSONSchema = {
    "type": "json_schema",
    "json_schema": {"name": "merge_check", "strict": True, "schema": _MergeCheck.model_json_schema()},
}


def label_clusters(
    team_id: int,
    clusters: list[SignatureCluster],
    signatures: list[InteractionSignature],
    interpretations: list[SignatureInterpretation],
    client: OpenAI | None = None,
) -> list[ClusterLabel]:
    """Labels in cluster order, one per action: a name shared by two clusters is checked, and so is a likely
    duplicate under another name, which merges into the more used event."""
    llm: OpenAI | None = client
    # Labeling threads ask for the client at the same time, and each build would open its own connection pool.
    lock = threading.Lock()

    def gateway() -> OpenAI:
        nonlocal llm
        with lock:
            if llm is None:
                llm = build_openai_client(
                    ai_product=AI_PRODUCT,
                    properties={"team_id": str(team_id)},
                    distinct_id=team_distinct_id(team_id),
                )
            return llm

    def label_one(cluster: SignatureCluster) -> ClusterLabel:
        if len(cluster.members) == 1:
            return _singleton_label(cluster, interpretations)
        return _label_cluster(gateway(), team_id, cluster, signatures, interpretations)

    with ThreadPoolExecutor(max_workers=LABEL_CONCURRENCY) as pool:
        labels = list(pool.map(label_one, clusters))
    checked = check_shared_names(gateway, team_id, labels, signatures, interpretations)
    merged = merge_near_duplicates(gateway, team_id, checked, signatures, interpretations)
    return keep_changes_apart(keep_value_controls_apart(merged, signatures), signatures)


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
    """Labels whose name another label also carries, merged into one event at the first of their positions when
    the model finds them one action, otherwise renamed apart."""
    positions_by_name: dict[str, list[int]] = {}
    for position, label in enumerate(labels):
        if label.name and label.members:
            positions_by_name.setdefault(label.name, []).append(position)
    shared = [positions for positions in positions_by_name.values() if len(positions) > 1]
    with ThreadPoolExecutor(max_workers=LABEL_CONCURRENCY) as pool:
        decided = list(
            pool.map(
                lambda positions: _check_one_name(
                    gateway(), team_id, [labels[p] for p in positions], signatures, interpretations
                ),
                shared,
            )
        )
    checked: list[ClusterLabel | None] = list(labels)
    for positions, decisions in zip(shared, decided):
        same = [position for position, (_, is_same) in zip(positions, decisions) if is_same]
        for position, (name, is_same) in zip(positions, decisions):
            checked[position] = None if is_same else replace(labels[position], name=name)
        ordered = sorted(same, key=lambda position: (-_clicks(labels[position], signatures), position))
        checked[same[0]] = _combine(labels[ordered[0]], [labels[position] for position in ordered[1:]])
    return [label for label in checked if label is not None]


def merge_near_duplicates(
    gateway: Callable[[], OpenAI],
    team_id: int,
    labels: list[ClusterLabel],
    signatures: list[InteractionSignature],
    interpretations: list[SignatureInterpretation],
) -> list[ClusterLabel]:
    """Labels where each likely duplicate that the model confirms is merged into the more used event, at its
    position."""
    clicks = [_clicks(label, signatures) for label in labels]
    by_anchor: dict[int, list[int]] = {}
    for pair in shortlist_merges(labels, signatures):
        candidates = by_anchor.setdefault(pair.anchor, [])
        if len(candidates) < MAX_CANDIDATES_PER_CHECK:
            candidates.append(pair.candidate)
    checks = sorted(by_anchor.items(), key=lambda check: (-clicks[check[0]], check[0]))
    with ThreadPoolExecutor(max_workers=LABEL_CONCURRENCY) as pool:
        decided = list(
            pool.map(
                lambda check: _check_merge(
                    gateway(), team_id, labels[check[0]], [labels[c] for c in check[1]], signatures, interpretations
                ),
                checks,
            )
        )

    # Anchors go from the most used down, and an event that merged away takes no merges of its own, so a
    # merge never chains two events that no call compared.
    merged_into: dict[int, int] = {}
    reasons: dict[int, str] = {}
    for (anchor, candidates), decisions in zip(checks, decided):
        if anchor in merged_into:
            continue
        for candidate, (same, reason) in zip(candidates, decisions):
            if same and candidate not in merged_into:
                merged_into[candidate] = anchor
                reasons[candidate] = reason

    return _apply_merges(labels, merged_into, reasons)


def _apply_merges(
    labels: list[ClusterLabel], merged_into: dict[int, int], reasons: dict[int, str]
) -> list[ClusterLabel]:
    """Labels in order, each anchor combined with the events merged into it, and every merged event dropped."""
    absorbed: dict[int, list[int]] = {}
    for candidate in sorted(merged_into):
        absorbed.setdefault(merged_into[candidate], []).append(candidate)
    result: list[ClusterLabel] = []
    for position, label in enumerate(labels):
        if position in merged_into:
            continue
        if position not in absorbed:
            result.append(label)
            continue
        others = absorbed[position]
        combined = _combine(label, [labels[other] for other in others])
        notes = " ".join(f"Merged {labels[other].name}: {reasons[other]}" for other in others if reasons[other])
        result.append(replace(combined, justification=f"{combined.justification} {notes}".strip()))
    return result


@frozen
class _MergePair:
    """Two label positions that may be one action: the more used event first."""

    anchor: int
    candidate: int


@frozen
class _MergeKey:
    """Something two events can share that suggests they are one action."""

    kind: Literal["href", "control", "label"]
    value: str
    href: str


def shortlist_merges(labels: list[ClusterLabel], signatures: list[InteractionSignature]) -> list[_MergePair]:
    """Pairs of label positions likely to be one action, the more used first, strongest evidence first."""
    named = [position for position, label in enumerate(labels) if label.name and label.members]
    clicks = {position: _clicks(labels[position], signatures) for position in named}
    rank = {position: shown for shown, position in enumerate(sorted(named, key=lambda p: (-clicks[p], p)))}

    holders: dict[_MergeKey, list[int]] = {}
    for position in named:
        for key in _merge_keys(labels[position], signatures):
            holders.setdefault(key, []).append(position)
    evidence: dict[_MergePair, set[str]] = {}
    for key, positions in holders.items():
        # A link target shared by many events is a popular page, not a generic control, so it keeps counting.
        if len(positions) < 2 or (key.kind != "href" and len(positions) > MAX_EVENTS_PER_KEY):
            continue
        for first, second in combinations(positions, 2):
            evidence.setdefault(_by_rank(first, second, rank), set()).add(key.kind)
    for first, second in combinations(named, 2):
        kind = _name_evidence(labels[first].name, labels[second].name)
        if kind:
            evidence.setdefault(_by_rank(first, second, rank), set()).add(kind)

    # Words in names only rank a pair, because alone they mislead: web_analytics_opened is a run of words in
    # web_analytics_opened_web_vitals_tab, which opens another page, and feature_flags_tab_opened (the tabs)
    # shares its object with feature_flags_tab_interacted (the search field above them).
    pairs = [
        pair
        for pair, kinds in evidence.items()
        if kinds - NAME_EVIDENCE and not _kept_apart(labels[pair.anchor], labels[pair.candidate], signatures)
    ]
    pairs.sort(
        key=lambda pair: (
            -sum(MERGE_EVIDENCE_WEIGHTS[kind] for kind in evidence[pair]),
            -min(clicks[pair.anchor], clicks[pair.candidate]),
            rank[pair.anchor],
            rank[pair.candidate],
        )
    )
    return pairs[:MAX_MERGE_PAIRS]


def _by_rank(first: int, second: int, rank: dict[int, int]) -> _MergePair:
    if rank[first] < rank[second]:
        return _MergePair(anchor=first, candidate=second)
    return _MergePair(anchor=second, candidate=first)


def _merge_keys(label: ClusterLabel, signatures: list[InteractionSignature]) -> set[_MergeKey]:
    keys: set[_MergeKey] = set()
    for index in label.members:
        signature = signatures[index]
        # A button with a link target sits inside a link, such as Dismiss on a notice that links to a page, so
        # the target says where the notice leads, not what the button does.
        if signature.href and signature.target_tag == "a":
            keys.add(_MergeKey(kind="href", value=signature.href, href=""))
        # A label or identifier with another link target leads somewhere else, so the target is part of the key.
        if signature.data_attr:
            keys.add(_MergeKey(kind="control", value=signature.data_attr, href=signature.href))
        if signature.label and not signature.label_is_value:
            keys.add(_MergeKey(kind="label", value=signature.label.strip().lower(), href=signature.href))
    return keys


def _name_evidence(first: str, second: str) -> str:
    """The kind of evidence two names give: name when one is a run of words in the other, as home_opened in
    navigation_home_opened, object when both act on the same object of two or more words, as feature_flag_saved
    and feature_flag_submitted, and empty otherwise."""
    shorter, longer = sorted((first.split("_"), second.split("_")), key=len)
    if len(shorter) < 2:
        return ""
    # Words in between change the object, as activity_opened against activity_events_opened.
    if any(longer[start : start + len(shorter)] == shorter for start in range(len(longer) - len(shorter) + 1)):
        return "name"
    return "object" if len(shorter) == len(longer) > 2 and shorter[:-1] == longer[:-1] else ""


def _kept_apart(first: ClusterLabel, second: ClusterLabel, signatures: list[InteractionSignature]) -> bool:
    """Whether the guards that keep changes and value controls in events of their own would split the pair again."""

    def kinds(label: ClusterLabel) -> set[tuple[bool, str]]:
        return {(_is_change(signatures[index]), _value_control(signatures[index])) for index in label.members}

    return kinds(first).isdisjoint(kinds(second))


def _combine(primary: ClusterLabel, others: list[ClusterLabel]) -> ClusterLabel:
    return replace(
        primary,
        confidence=min(label.confidence for label in [primary, *others]),
        members=[index for label in [primary, *others] for index in label.members],
        rejected=[verdict for label in [primary, *others] for verdict in label.rejected],
    )


def _clicks(label: ClusterLabel, signatures: list[InteractionSignature]) -> int:
    return sum(signatures[index].clicks for index in label.members)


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
) -> list[tuple[str, bool]]:
    """Per group, its name after the check and whether it is the same action as the most used group."""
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
    names = [(shared, True)] * len(groups)
    for shown, position in enumerate(order[1:], start=1):
        decision = decisions[shown]
        if not decision.same_as_first:
            # A split without a name keeps the shared one, which is no worse than before the check.
            names[position] = (normalize_event_name(decision.name) or shared, False)
    return names


def _check_merge(
    llm: OpenAI,
    team_id: int,
    anchor: ClusterLabel,
    candidates: list[ClusterLabel],
    signatures: list[InteractionSignature],
    interpretations: list[SignatureInterpretation],
) -> list[tuple[bool, str]]:
    """Per candidate, whether the model finds it the same action as the anchor, and its reason."""
    blocks = []
    for shown, group in enumerate([anchor, *candidates]):
        lines = [
            f"  - [{signatures[index].clicks:,} clicks] {interpretations[index].sentence}"
            for index in sorted(group.members, key=lambda index: -signatures[index].clicks)[:MEMBERS_SHOWN_PER_GROUP]
        ]
        blocks.append(f"{shown}. {group.name}: {group.description}\n" + "\n".join(lines))
    messages: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": MERGE_CHECK_PROMPT},
        {"role": "user", "content": "Groups:\n" + "\n".join(blocks)},
    ]
    response = llm.with_options(max_retries=1).chat.completions.create(
        model=MODEL,
        messages=messages,
        user=team_distinct_id(team_id),
        timeout=TIMEOUT_SECONDS,
        max_completion_tokens=MAX_OUTPUT_TOKENS,
        response_format=MERGE_CHECK_FORMAT,
    )
    parsed = _MergeCheck.model_validate_json(response.choices[0].message.content or "")
    decisions = {decision.index: decision for decision in parsed.groups}
    # A candidate without a decision stays apart, which is the outcome a missing check had anyway.
    return [
        (decisions[shown].same_as_first, decisions[shown].reason.strip()) if shown in decisions else (False, "")
        for shown in range(1, len(candidates) + 1)
    ]
