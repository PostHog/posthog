"""
Facade for semantic_autocapture.

The ONLY module other products are allowed to import.
Accept frozen dataclasses, call logic/, return frozen
dataclasses. Never return ORM instances or import DRF.
"""

from __future__ import annotations

from posthog.models.team import Team

from ..logic import rendering, signatures
from . import contracts


def extract_signatures(input: contracts.SignatureExtractionInput) -> list[contracts.InteractionSignature]:
    team = Team.objects.get(id=input.team_id)
    return signatures.extract_signatures(team=team, params=input)


def render_signature(signature: contracts.InteractionSignature) -> str:
    return rendering.render_signature(signature)
