"""
Group signatures that mean the same thing: embed each one's interpretation and cluster the vectors.

Two signatures of one control land in one cluster even when the model named them differently in
different batches, which is the drift the clustering step exists to absorb.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Literal

import numpy as np
from sklearn.cluster import AgglomerativeClustering

from posthog.api.embedding_worker import generate_embedding
from posthog.models.team import Team

from ..facade.contracts import InteractionSignature, SignatureCluster, SignatureInterpretation

logger = logging.getLogger(__name__)

EMBEDDING_MODEL = "text-embedding-3-small-1536"
EMBEDDING_PREFIX = "Product interaction: "
EMBED_CONCURRENCY = 8
EMBED_TIMEOUT_SECONDS = 30
# Cosine distance under which two interpretations count as one action. Smaller means more, tighter clusters.
# A wrong merge corrupts a metric silently, so the default sits where pairwise precision stays above 0.9.
DEFAULT_DISTANCE_THRESHOLD = 0.15

TextVariant = Literal["intent", "sentence"]
Embedder = Callable[[str], list[float]]


def embedding_text(
    signature: InteractionSignature, interpretation: SignatureInterpretation, variant: TextVariant
) -> str:
    """The text that stands for a signature in embedding space: the model's reading, or the raw sentence."""
    if variant == "sentence" or not interpretation.nameable:
        return interpretation.sentence
    return reading_text(interpretation)


def reading_text(interpretation: SignatureInterpretation) -> str:
    return f"{interpretation.intent} ({interpretation.event_name.replace('_', ' ')})"


def worker_embedder(team: Team) -> Embedder:
    def embed(text: str) -> list[float]:
        return generate_embedding(team, text, model=EMBEDDING_MODEL, timeout=EMBED_TIMEOUT_SECONDS).embedding

    return embed


def embed_texts(texts: list[str], embedder: Embedder) -> tuple[np.ndarray, list[int]]:
    """Vectors for the texts that embedded, and the indices of those texts, so callers can realign.

    Each distinct text is requested once, because many signatures share one reading. A text that fails
    to embed drops out at every index that holds it.
    """
    if not texts:
        return np.zeros((0, 0), dtype=np.float32), []

    def embed_or_none(text: str) -> np.ndarray | None:
        try:
            return np.asarray(embedder(EMBEDDING_PREFIX + text), dtype=np.float32)
        except Exception:
            logger.exception("semantic_autocapture.embedding_failed")
            return None

    distinct = list(dict.fromkeys(texts))
    with ThreadPoolExecutor(max_workers=EMBED_CONCURRENCY) as pool:
        results = dict(zip(distinct, pool.map(embed_or_none, distinct)))
    vectors = {text: vector for text, vector in results.items() if vector is not None}
    valid = [index for index, text in enumerate(texts) if text in vectors]
    if not valid:
        return np.zeros((0, 0), dtype=np.float32), []
    matrix = np.stack([vectors[texts[index]] for index in valid])
    return matrix, valid


def cluster_embeddings(embeddings: np.ndarray, distance_threshold: float) -> np.ndarray:
    """One integer label per row, from average-linkage agglomerative clustering on cosine distance."""
    if len(embeddings) == 0:
        return np.array([], dtype=np.int64)
    if len(embeddings) == 1:
        return np.array([0], dtype=np.int64)
    clusterer = AgglomerativeClustering(
        metric="cosine", linkage="average", distance_threshold=distance_threshold, n_clusters=None
    )
    return clusterer.fit_predict(embeddings)


def medoid(embeddings: np.ndarray, rows: list[int]) -> int:
    """The row whose vector lies closest to the cluster's centroid by cosine similarity."""
    if len(rows) == 1:
        return rows[0]
    matrix = embeddings[rows]
    centroid = matrix.mean(axis=0)
    norms = np.linalg.norm(matrix, axis=1) * (np.linalg.norm(centroid) or 1.0)
    similarities = (matrix @ centroid) / np.where(norms == 0, 1.0, norms)
    return rows[int(np.argmax(similarities))]


def cluster_signatures(
    signatures: list[InteractionSignature],
    interpretations: list[SignatureInterpretation],
    embedder: Embedder,
    variant: TextVariant = "intent",
    distance_threshold: float = DEFAULT_DISTANCE_THRESHOLD,
) -> list[SignatureCluster]:
    """Clusters over the nameable signatures, largest by clicks first; members are indices into the input.

    Signatures the model could not name all read alike ("Click button on page x") and would cluster into
    junk groups, so they stay out until the maintenance step matches them against approved events.
    """
    if len(signatures) != len(interpretations):
        raise ValueError("Each signature needs exactly one interpretation")
    candidates = [index for index, item in enumerate(interpretations) if item.nameable]
    texts = [embedding_text(signatures[index], interpretations[index], variant) for index in candidates]
    embeddings, embedded = embed_texts(texts, embedder)
    valid = [candidates[position] for position in embedded]
    labels = cluster_embeddings(embeddings, distance_threshold)

    rows_by_label: dict[int, list[int]] = {}
    for row, label in enumerate(labels):
        rows_by_label.setdefault(int(label), []).append(row)

    clusters: list[SignatureCluster] = []
    for rows in rows_by_label.values():
        members = sorted((valid[row] for row in rows), key=lambda index: -signatures[index].clicks)
        names = Counter(interpretations[index].event_name for index in members if interpretations[index].nameable)
        clusters.append(
            SignatureCluster(
                members=members,
                representative=valid[medoid(embeddings, rows)],
                clicks=sum(signatures[index].clicks for index in members),
                event_names=[name for name, _ in names.most_common()],
            )
        )
    return sorted(clusters, key=lambda cluster: -cluster.clicks)
