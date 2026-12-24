"""Ranking observations and reading the stored ranks of the current anchor version."""

import uuid
from collections.abc import Collection, Mapping

from django.db.models import Exists, OuterRef, QuerySet

from posthog.dataclasses import frozen

from products.replay_vision.backend.models.replay_observation import ReplayObservation
from products.replay_vision.backend.models.replay_observation_rank import ReplayObservationRank
from products.replay_vision.backend.observation_ranks import NewRank, record_ranks

from . import taxonomy


@frozen
class RankRequest:
    team_id: int
    scanner_id: str
    observation_id: str
    vector: list[float]


def as_uuid(observation_id: str) -> uuid.UUID | None:
    # A message's document id is an unchecked string, so its spelling may differ from the UUID Postgres returns.
    try:
        return uuid.UUID(observation_id)
    except ValueError:
        return None


@frozen
class RankState:
    scanner_id: str
    current: bool
    grouped: bool


def rank_states(team_id: int, observation_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, RankState]:
    """Each observation's stored scanner and whether it has a rank under the current anchors and a feed group, in one
    read. A deleted observation is left out."""
    ranks = current_ranks(team_id).filter(observation_id=OuterRef("id"))
    rows = (
        ReplayObservation.objects.filter(team_id=team_id, id__in=observation_ids)
        .annotate(current=Exists(ranks), grouped=Exists(ranks.filter(feed_group_id__isnull=False)))
        .values_list("id", "scanner_id", "current", "grouped")
    )
    return {
        observation_id: RankState(scanner_id=str(scanner_id), current=current, grouped=grouped)
        for observation_id, scanner_id, current, grouped in rows
    }


def save_ranks(team_id: int, ranks: Mapping[str, taxonomy.HighlightRank]) -> set[uuid.UUID]:
    """Write the rank rows in the caller's transaction, keeping any existing rank under the current anchors, so a
    redelivered result changes nothing. Returns the observations it wrote a row for."""
    return record_ranks(
        team_id,
        taxonomy.ANCHOR_VERSION,
        {
            observation_id: NewRank(contrast=rank.contrast, category=rank.category)
            for observation_id, rank in ranks.items()
        },
    )


def current_ranks(team_id: int) -> QuerySet[ReplayObservationRank]:
    """The team's rank rows written under the current anchors."""
    return ReplayObservationRank.objects.for_team(team_id).filter(anchor_version=taxonomy.ANCHOR_VERSION)
