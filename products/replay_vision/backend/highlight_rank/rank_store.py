"""Ranking one observation and reading the stored ranks of the current anchor version."""

from typing import Literal

from django.db import transaction
from django.db.models import QuerySet

from asgiref.sync import sync_to_async

from posthog.dataclasses import frozen

from products.replay_vision.backend.models.replay_observation import ReplayObservation
from products.replay_vision.backend.models.replay_observation_rank import ReplayObservationRank
from products.replay_vision.backend.observation_ranks import NewRank, record_ranks

from . import classification, taxonomy


@frozen
class RankRequest:
    team_id: int
    scanner_id: str
    observation_id: str
    vector: list[float]


async def rank_observation(request: RankRequest) -> Literal["ranked", "already_ranked", "missing"]:
    """Rank one observation from its embedding and save its rank row, unless it has one under the current anchors.

    Keeping an existing rank makes a redelivered result harmless, and keeps the feed group and search theme
    written next to it.
    """
    observation = await (
        ReplayObservation.objects.filter(team_id=request.team_id, id=request.observation_id).values("id").afirst()
    )
    # A deleted observation, or a deleted team, leaves nothing to rank.
    if observation is None:
        return "missing"
    # The scoped manager resolves the team synchronously, so the check runs off the event loop.
    if await sync_to_async(_has_current_rank)(request.team_id, request.observation_id):
        return "already_ranked"
    rank = classification.classify(request.vector, await classification.anchor_vectors(request.team_id))
    written = await sync_to_async(_save_rank)(request.team_id, request.observation_id, rank)
    return "ranked" if written else "already_ranked"


def _save_rank(team_id: int, observation_id: str, rank: taxonomy.HighlightRank) -> bool:
    new_rank = NewRank(contrast=rank.contrast, category=rank.category)
    with transaction.atomic():
        return record_ranks(team_id, taxonomy.ANCHOR_VERSION, {observation_id: new_rank}) > 0


def _has_current_rank(team_id: int, observation_id: str) -> bool:
    return current_ranks(team_id).filter(observation_id=observation_id).exists()


def has_feed_group(team_id: int, observation_id: str) -> bool:
    """Whether the observation's current rank already has its feed group, so assigning semantics again changes nothing."""
    return current_ranks(team_id).filter(observation_id=observation_id, feed_group_id__isnull=False).exists()


def current_ranks(team_id: int) -> QuerySet[ReplayObservationRank]:
    """The team's rank rows written under the current anchors."""
    return ReplayObservationRank.objects.for_team(team_id).filter(anchor_version=taxonomy.ANCHOR_VERSION)
