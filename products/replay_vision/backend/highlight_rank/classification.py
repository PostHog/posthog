"""Classifying an observation's embedding against the category anchors."""

import asyncio

from django.core.cache import cache

import numpy as np

from posthog.api.embedding_worker import async_generate_embedding
from posthog.models.team import Team

from products.replay_vision.backend.embeddings import OBSERVATION_EMBEDDING_MODEL

from . import taxonomy

_ANCHOR_CACHE_TTL_S = 7 * 24 * 3600

_ANCHOR_CACHE_KEY = (
    f"replay-vision:highlight-rank-anchors:v{taxonomy.ANCHOR_VERSION}:{OBSERVATION_EMBEDDING_MODEL.value}"
)


def normalize(matrix: np.ndarray) -> np.ndarray:
    return matrix / np.linalg.norm(matrix, axis=-1, keepdims=True)


# The anchors never change within a version, so each process keeps them after the first read.
_anchors_in_process: dict[taxonomy.HighlightCategory, np.ndarray] | None = None


async def anchor_vectors(team_id: int) -> dict[taxonomy.HighlightCategory, np.ndarray]:
    """Unit vectors for every anchor, embedded once and cached across teams.

    Embedded under the calling team because the worker gates every call on a team's AI opt-in, and
    a team that ranks observations has already passed that gate.
    """
    global _anchors_in_process
    if _anchors_in_process is None:
        _anchors_in_process = await _load_anchor_vectors(team_id)
    return _anchors_in_process


async def _load_anchor_vectors(team_id: int) -> dict[taxonomy.HighlightCategory, np.ndarray]:
    vectors: dict[taxonomy.HighlightCategory, list[list[float]]] | None = await cache.aget(_ANCHOR_CACHE_KEY)
    if vectors is None:
        team = await Team.objects.aget(id=team_id)
        embedded = await asyncio.gather(
            *(
                async_generate_embedding(team, text, model=OBSERVATION_EMBEDDING_MODEL.value)
                for texts in taxonomy.ANCHORS.values()
                for text in texts.values()
            )
        )
        rows = iter(response.embedding for response in embedded)
        vectors = {category: [next(rows) for _ in texts] for category, texts in taxonomy.ANCHORS.items()}
        await cache.aset(_ANCHOR_CACHE_KEY, vectors, _ANCHOR_CACHE_TTL_S)
    anchors = {category: normalize(np.array(rows, dtype=float)) for category, rows in vectors.items()}
    return anchors


def classify(
    vector: list[float] | np.ndarray, anchors: dict[taxonomy.HighlightCategory, np.ndarray]
) -> taxonomy.HighlightRank:
    """The closest issue category and its lead over the closest routine anchor, given unit anchors.

    A negative lead means the observation reads more like routine than like any issue, and the
    category is then routine.
    """
    unit = normalize(np.asarray(vector, dtype=float))
    by_category = {category: anchors[category] @ unit for category in taxonomy.ANCHORS}
    closest = {category: float(np.max(sims)) for category, sims in by_category.items()}
    category = max(taxonomy.ISSUE_CATEGORIES, key=lambda c: closest[c])
    contrast = round(closest[category] - closest["routine"], 4)
    return taxonomy.HighlightRank(category=category if contrast > 0 else "routine", contrast=contrast)
