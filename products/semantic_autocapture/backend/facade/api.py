"""
Facade for semantic_autocapture.

The ONLY module other products are allowed to import.
Accept frozen dataclasses, call logic/, return frozen
dataclasses. Never return ORM instances or import DRF.
"""

from __future__ import annotations

from posthog.llm.gateway_client import build_openai_client, team_distinct_id
from posthog.models.team import Team

from ..logic import actions, clustering, interpretation, labeling, maintenance, rendering, signatures
from . import contracts


def extract_signatures(input: contracts.SignatureExtractionInput) -> list[contracts.InteractionSignature]:
    team = Team.objects.get(id=input.team_id)
    return signatures.extract_signatures(team=team, params=input)


def render_signature(signature: contracts.InteractionSignature) -> str:
    return rendering.render_signature(signature)


def interpret_signatures(
    team_id: int, signatures_to_interpret: list[contracts.InteractionSignature]
) -> list[contracts.SignatureInterpretation]:
    return interpretation.interpret_signatures(team_id=team_id, signatures=signatures_to_interpret)


def cluster_signatures(
    team_id: int,
    signatures_to_cluster: list[contracts.InteractionSignature],
    interpretations: list[contracts.SignatureInterpretation],
    variant: clustering.TextVariant = "intent",
    distance_threshold: float = clustering.DEFAULT_DISTANCE_THRESHOLD,
) -> list[contracts.SignatureCluster]:
    team = Team.objects.get(id=team_id)
    return clustering.cluster_signatures(
        signatures_to_cluster,
        interpretations,
        embedder=clustering.worker_embedder(team),
        variant=variant,
        distance_threshold=distance_threshold,
    )


def label_clusters(
    team_id: int,
    clusters: list[contracts.SignatureCluster],
    signatures_in_clusters: list[contracts.InteractionSignature],
    interpretations: list[contracts.SignatureInterpretation],
) -> list[contracts.ClusterLabel]:
    return labeling.label_clusters(
        team_id=team_id, clusters=clusters, signatures=signatures_in_clusters, interpretations=interpretations
    )


def propose_actions(
    team_id: int,
    labels: list[contracts.ClusterLabel],
    signatures_in_labels: list[contracts.InteractionSignature],
) -> list[contracts.ProposedAction]:
    team = Team.objects.get(id=team_id)
    return actions.propose_actions(labels, signatures_in_labels, team.data_attributes or [])


def maintain_events(
    team_id: int,
    approved: list[contracts.ApprovedEvent],
    signatures_seen: list[contracts.InteractionSignature],
    interpretations: list[contracts.SignatureInterpretation],
) -> list[contracts.MaintenanceMatch]:
    team = Team.objects.get(id=team_id)
    llm = build_openai_client(
        "product_analytics",
        ai_product=interpretation.AI_PRODUCT,
        properties={"team_id": str(team_id)},
        distinct_id=team_distinct_id(team_id),
    )
    return maintenance.maintain_events(
        llm,
        team_id,
        approved,
        signatures_seen,
        interpretations,
        embedder=clustering.worker_embedder(team),
        data_attributes=team.data_attributes or [],
    )
