"""
Contract types for semantic_autocapture.

Frozen dataclasses that define what this product exposes.
No Django imports. Used by facade as inputs/outputs.
"""

from datetime import datetime
from typing import Literal

from pydantic.dataclasses import dataclass


@dataclass(frozen=True)
class SignatureExtractionInput:
    team_id: int
    date_from: datetime
    date_to: datetime
    # Signatures with fewer clicks are long-tail noise (dynamic text, one-off pages) and are not returned.
    min_clicks: int = 10
    limit: int = 5000
    # How many elements of the chain, innermost first, count as the clicked control when no click target
    # (a button, link or form control) sits further up; anything above them is the control's surroundings.
    context_depth: int = 3


@dataclass(frozen=True)
class InteractionSignature:
    """One distinct element on one page, with everything about it that survives a re-render."""

    path: str
    event_type: str
    target_tag: str
    label: str
    data_attr: str
    # The nearest named thing above the control: a data attribute, an accessible name or a landmark role.
    ancestor: str
    href: str
    clicks: int
    people: int
    first_seen: datetime
    last_seen: datetime
    sample_chain: str
    sample_url: str
    # True when the label is data or state, such as the current date range, so it varies for one control.
    label_is_value: bool = False


@dataclass(frozen=True)
class SignatureInterpretation:
    """What a person does with one signature, read by a model from the rendered sentence."""

    sentence: str
    intent: str
    event_name: str
    nameable: bool


@dataclass(frozen=True)
class SignatureCluster:
    """Signatures whose interpretations embed close together: one candidate event."""

    members: list[int]
    representative: int
    clicks: int
    event_names: list[str]


@dataclass(frozen=True)
class MemberVerdict:
    """Whether one cluster member is the same action as the rest, and why."""

    index: int
    belongs: bool
    reason: str


@dataclass(frozen=True)
class ProposedActionStep:
    """One Action step of a proposed event, in the fields an Action step stores, and the signatures it covers."""

    event_type: str
    tag_name: str | None
    selector: str | None
    text: str | None
    href: str | None
    href_matching: Literal["exact", "regex"] | None
    url: str | None
    url_matching: Literal["regex"] | None
    members: list[int]


@dataclass(frozen=True)
class ProposedAction:
    """A named event as Action steps. Members that no step can match without matching another control are left for review."""

    name: str
    steps: list[ProposedActionStep]
    for_review: list[int]


@dataclass(frozen=True)
class ApprovedExample:
    """A control an approved event was built from, with the model's reading of it."""

    signature: InteractionSignature
    reading: SignatureInterpretation


@dataclass(frozen=True)
class ApprovedEvent:
    """An event a reviewer approved: its Action steps, and the controls it was built from."""

    name: str
    description: str
    steps: list[ProposedActionStep]
    examples: list[ApprovedExample]


@dataclass(frozen=True)
class MaintenanceMatch:
    """A signature no approved step matches, matched to an approved event: a step to append, or one for review."""

    event: int
    signature: int
    distance: float
    step: ProposedActionStep | None
    reason: str


@dataclass(frozen=True)
class ClusterLabel:
    """A cluster named as one event, with the merge justified member by member."""

    name: str
    description: str
    justification: str
    confidence: float
    members: list[int]
    rejected: list[MemberVerdict]
