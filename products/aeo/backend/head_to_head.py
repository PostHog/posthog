"""Head-to-head between the project's brand and each competitor: in the answers whose text names both,
the share that names the project first.

The mention offsets are stored on the brand rows, so the read never loads the answer text.
"""

from __future__ import annotations

import uuid
import datetime as dt
from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from django.db import connection

from posthog.dataclasses import frozen
from posthog.models.scoping.manager import resolve_effective_team_id

from products.aeo.backend.catalog import own_domains
from products.aeo.backend.facade.contracts import (
    BrandNotFoundError,
    HeadToHead,
    HeadToHeadPrompt,
    HeadToHeadTopic,
    PromptSetHeadToHeadPrompts,
)
from products.aeo.backend.models import AEOBrand, AEOPrompt
from products.aeo.backend.scope import NAMED_SCOPE_SQL, CheckScope, named_scope_sql_params
from products.aeo.backend.window import CheckWindow

# One row per answer that names both the project and a competitor, with both first mention offsets and both
# places by first mention among the brands passed in. Every own brand stands for the project, so its offset
# is the earliest of theirs. Both brand reads stay inside
# `aeo_check_brand_window_idx`, and the checks inside `aeo_check_window_cover_idx`. Postgres materializes `own` and
# `rival` because they are read more than once, so each joins the scoped checks itself: a narrow topic or engine
# then ranks only its own answers, not the whole window's.
_SHARED_ANSWERS_SQL = f"""
    WITH answered AS MATERIALIZED (
        SELECT check_row.id, check_row.prompt_id, check_row.prompt_topic
        FROM posthog_aeo_citation_check AS check_row
        WHERE check_row.team_id = %(team_id)s AND check_row.created_at >= %(since)s
            AND check_row.created_at < %(until)s AND check_row.check_failed = false
            AND check_row.mode = 'web_search'
            AND {NAMED_SCOPE_SQL}
    ),
    own AS (
        SELECT check_brand.citation_check_id AS id, min(check_brand.first_position) AS position
        FROM posthog_aeo_check_brand AS check_brand
        JOIN answered ON answered.id = check_brand.citation_check_id
        WHERE check_brand.team_id = %(team_id)s AND check_brand.created_at >= %(since)s
            AND check_brand.created_at < %(until)s AND check_brand.brand_id = ANY(%(own_ids)s::uuid[])
            AND check_brand.first_position IS NOT NULL
        GROUP BY check_brand.citation_check_id
    ),
    rival AS (
        SELECT check_brand.citation_check_id AS id, check_brand.brand_id, check_brand.first_position AS position
        FROM posthog_aeo_check_brand AS check_brand
        JOIN answered ON answered.id = check_brand.citation_check_id
        WHERE check_brand.team_id = %(team_id)s AND check_brand.created_at >= %(since)s
            AND check_brand.created_at < %(until)s AND check_brand.brand_id = ANY(%(rival_ids)s::uuid[])
            AND check_brand.first_position IS NOT NULL
    ),
    placed AS (
        SELECT named.id, named.brand_id, rank() OVER (PARTITION BY named.id ORDER BY named.position) AS place
        FROM (
            SELECT own.id, NULL::uuid AS brand_id, own.position FROM own
            UNION ALL
            SELECT rival.id, rival.brand_id, rival.position FROM rival
        ) AS named
    )
    SELECT rival.brand_id, {{group}}, count(*), count(*) FILTER (WHERE own.position < rival.position),
        sum(own_place.place), sum(rival_place.place)
    FROM rival
    JOIN own ON own.id = rival.id
    JOIN answered ON answered.id = rival.id
    JOIN placed AS own_place ON own_place.id = rival.id AND own_place.brand_id IS NULL
    JOIN placed AS rival_place ON rival_place.id = rival.id AND rival_place.brand_id = rival.brand_id
    GROUP BY 1, 2
"""

# Spellings of a topic that differ only in letter case are one topic, labeled by the spelling that sorts
# first by code point, as the topic lists do.
_BY_TOPIC_SQL = _SHARED_ANSWERS_SQL.format(group='lower(answered.prompt_topic), min(answered.prompt_topic COLLATE "C")')
_BY_PROMPT_SQL = _SHARED_ANSWERS_SQL.format(group="answered.prompt_id")


@frozen
class _TopicCount:
    topic_key: str
    label: str
    shared_answers: int
    own_first: int
    own_place_sum: int
    rival_place_sum: int


def head_to_heads(
    team_id: int,
    *,
    own_ids: Sequence[uuid.UUID],
    rival_ids: Sequence[uuid.UUID],
    since: dt.datetime,
    until: dt.datetime,
    scope: CheckScope,
) -> dict[uuid.UUID, HeadToHead]:
    """Per competitor brand, the answers in the window and scope that name it and the project, and the topics
    of those answers. Places count the brands of `own_ids` and `rival_ids` ahead, so pass every ranked brand.
    A competitor no answer names next to the project has no head-to-head."""
    if not own_ids or not rival_ids:
        return {}
    rows = _run(_BY_TOPIC_SQL, team_id, own_ids=own_ids, rival_ids=rival_ids, since=since, until=until, scope=scope)
    by_brand: defaultdict[uuid.UUID, list[_TopicCount]] = defaultdict(list)
    for brand_id, topic_key, label, shared, own_first, own_place_sum, rival_place_sum in rows:
        by_brand[brand_id].append(
            _TopicCount(
                topic_key=topic_key or "",
                label=label or "",
                shared_answers=shared,
                own_first=own_first,
                own_place_sum=own_place_sum,
                rival_place_sum=rival_place_sum,
            )
        )
    return {brand_id: _head_to_head(counts) for brand_id, counts in by_brand.items()}


def get_head_to_head_prompts(
    team_id: int, *, domain: str, window: CheckWindow, scope: CheckScope
) -> PromptSetHeadToHeadPrompts:
    """The prompts with shared answers between the project and the brand on `domain` in the window and
    `scope`, most shared answers first. Raises BrandNotFoundError when `domain` is not a brand in the catalog,
    or is one of the project's own."""
    own = own_domains(team_id)
    rival = AEOBrand.objects.for_team(team_id).filter(domain=domain.lower()).exclude(domain__in=own).first()
    if rival is None or scope.topic is None:
        raise BrandNotFoundError(domain)
    own_ids = list(AEOBrand.objects.for_team(team_id).filter(domain__in=own).values_list("id", flat=True))
    rows = (
        _run(
            _BY_PROMPT_SQL,
            team_id,
            own_ids=own_ids,
            rival_ids=[rival.id],
            since=window.start,
            until=window.until,
            scope=scope,
        )
        if own_ids
        else []
    )
    texts = dict(
        AEOPrompt.objects.for_team(team_id).filter(id__in=[row[1] for row in rows]).values_list("id", "prompt")
    )
    prompts = sorted(
        (
            HeadToHeadPrompt(
                prompt_id=str(prompt_id),
                prompt=texts.get(prompt_id, ""),
                shared_answers=shared,
                own_first=own_first,
                own_first_share=own_first / shared,
            )
            for _, prompt_id, shared, own_first, *_places in rows
        ),
        key=lambda prompt: (-prompt.shared_answers, prompt.prompt, prompt.prompt_id),
    )
    return PromptSetHeadToHeadPrompts(
        days=window.days,
        window_from=window.window_from,
        window_to=window.window_to,
        branded=scope.segment,
        engine=scope.engine,
        topic=scope.topic,
        domain=rival.domain,
        name=rival.name or rival.domain,
        prompts=tuple(prompts),
    )


def _run(
    sql: str,
    team_id: int,
    *,
    own_ids: Sequence[uuid.UUID],
    rival_ids: Sequence[uuid.UUID],
    since: dt.datetime,
    until: dt.datetime,
    scope: CheckScope,
) -> list[tuple[Any, ...]]:
    with connection.cursor() as cursor:
        cursor.execute(
            sql,
            {
                # Raw SQL has to map a child environment to its parent, as the ORM does.
                "team_id": resolve_effective_team_id(team_id),
                "since": since,
                "until": until,
                "own_ids": list(own_ids),
                "rival_ids": list(rival_ids),
                **named_scope_sql_params(scope),
            },
        )
        return cursor.fetchall()


def _head_to_head(counts: list[_TopicCount]) -> HeadToHead:
    shared = sum(count.shared_answers for count in counts)
    own_first = sum(count.own_first for count in counts)
    # Prompts without a topic go last, because their row is the rest and not a topic to compare.
    ordered = sorted(counts, key=lambda count: (count.topic_key == "", -count.shared_answers, count.topic_key))
    return HeadToHead(
        shared_answers=shared,
        own_first=own_first,
        own_first_share=own_first / shared,
        topics=tuple(
            HeadToHeadTopic(
                topic=count.label,
                shared_answers=count.shared_answers,
                own_first=count.own_first,
                own_first_share=count.own_first / count.shared_answers,
                own_average_place=count.own_place_sum / count.shared_answers,
                rival_average_place=count.rival_place_sum / count.shared_answers,
            )
            for count in ordered
        ),
    )
