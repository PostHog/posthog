"""Batch audience sizing: the preview counts the editor shows, and the account audience pages the Node
batch resolver walks when it sends."""

import json
import hashlib
from typing import Any

from django.core.cache import cache

from posthog.models.property import GroupTypeIndex
from posthog.models.team.team import Team
from posthog.models.user import User

from products.access_control.backend.facade import api as access_control_api
from products.access_control.backend.facade.property_access import restriction_fingerprint
from products.feature_flags.backend.user_blast_radius import (
    BlastRadiusResult,
    blast_radius_data_scopes,
    get_user_blast_radius,
    unevaluable_filters_as_validation_errors,
)
from products.workflows.backend.facade.contracts import AudiencePage, AudienceSize, RealtimeAudienceCohort
from products.workflows.backend.services.account_audience import (
    ACCOUNT_BATCH_SIZE,
    get_account_audience_count,
    get_account_audience_page,
    get_account_group_type_name as _get_account_group_type_name,
    is_account_audience,
)
from products.workflows.backend.services.audience_v2 import get_dedupe_audience_count_v2, get_person_audience_count_v2
from products.workflows.backend.services.batch_audience import (
    EMAIL_DEDUPE_KEY,
    can_read_email,
    reject_audience_reading_restricted_properties,
)
from products.workflows.backend.services.batch_audience_cohorts import (
    find_realtime_behavioral_cohort,
    realtime_audience_cohort,
    realtime_cohort_can_finish,
    realtime_cohort_is_ready,
    realtime_cohort_status,
    reject_uncalculated_cohorts,
)
from products.workflows.backend.services.batch_audience_test_accounts import (
    skipped_test_account_filter_keys,
    with_person_test_account_filters,
)
from products.workflows.backend.utils.batch_trigger_limit import resolve_batch_audience_limit

# An open send screen re-sizes a realtime cohort audience every few seconds while the cohort calculates. The
# project's person total only gives the count context, so it is counted once per window, not on every check.
REALTIME_AUDIENCE_TOTAL_CACHE_SECONDS = 600
# The editor re-sizes the audience on every open and every filter edit, so the same audience is counted again and
# again within minutes, and each count reads the team's whole person table. The preview is a sampled estimate, so a
# few minutes of staleness doesn't change what it tells the user.
AUDIENCE_COUNT_CACHE_SECONDS = 600


def audience_sizing_data_scopes(filters: dict[str, Any], is_group: bool) -> list[str]:
    """The API scopes, beyond workflow read, that sizing an audience needs for the data its filters read."""
    return blast_radius_data_scopes(filters.get("properties"), is_group=is_group)


def _realtime_audience_total(team: Team) -> int:
    cache_key = f"workflows:realtime_audience_person_total:{team.pk}"
    total = cache.get(cache_key)
    if not isinstance(total, int):
        total = get_person_audience_count_v2(team, {"properties": []}).total
        cache.set(cache_key, total, REALTIME_AUDIENCE_TOTAL_CACHE_SECONDS)
    return total


def _count_audience(
    team: Team,
    filters: dict,
    group_type_index: GroupTypeIndex | None,
    dedupe_key: str | None,
    user: User | None,
) -> BlastRadiusResult:
    if group_type_index is not None:
        return get_user_blast_radius(team, filters, group_type_index, user=user)
    if dedupe_key is not None:
        return get_dedupe_audience_count_v2(team, filters, dedupe_key, user=user)
    return get_person_audience_count_v2(team, filters, user=user)


def _cached_count_audience(
    team: Team,
    filters: dict,
    group_type_index: GroupTypeIndex | None,
    dedupe_key: str | None,
    user: User | None,
    reuse_cached: bool,
) -> BlastRadiusResult:
    # get_audience_size first refuses any filter that the user's property rules mask differently from the
    # default rules, so a count that reaches here depends only on the default rules. Their fingerprint in the key
    # drops a cached count once a default rule changes.
    default_restrictions = access_control_api.get_restricted_properties_with_group_type_index_for_team(
        user=None, team_id=team.pk
    )
    audience = json.dumps(
        [
            filters,
            group_type_index,
            dedupe_key,
            team.test_account_filters,
            restriction_fingerprint(default_restrictions),
        ],
        sort_keys=True,
        default=str,
    )
    cache_key = f"workflows:audience_count:{team.pk}:{hashlib.sha256(audience.encode()).hexdigest()}"
    cached = cache.get(cache_key) if reuse_cached else None
    if isinstance(cached, tuple) and len(cached) == 2:
        return BlastRadiusResult(affected=cached[0], total=cached[1])
    # A fresh count is stored too, so a preview right after a send check shows the number the check used.
    result = _count_audience(team, filters, group_type_index, dedupe_key, user)
    cache.set(cache_key, (result.affected, result.total), AUDIENCE_COUNT_CACHE_SECONDS)
    return result


def _top_level_cohort_ids(filters: dict) -> list[int | str]:
    """Cohort ids of the audience's top-level conditions, the only ones the pickers can show and clear."""
    properties = filters.get("properties")
    if not isinstance(properties, list):
        return []
    return [
        condition["value"]
        for condition in properties
        if isinstance(condition, dict)
        and condition.get("type") == "cohort"
        and isinstance(condition.get("value"), int | str)
    ]


def reject_launch_reading_restricted_properties(team_id: int, filters: dict[str, Any], user: User) -> None:
    """Refuse a batch run or schedule for an audience whose preview this user would be refused."""
    # An account audience and a realtime cohort read no masked property, so their preview skips this check too.
    if is_account_audience(filters):
        return
    team = Team.objects.get(id=team_id)
    if realtime_audience_cohort(team.project_id, filters) is not None:
        return
    reject_audience_reading_restricted_properties(team, filters, user)


def get_audience_size(
    *,
    team_id: int,
    filters: dict,
    group_type_index: GroupTypeIndex | None,
    dedupe_key: str | None,
    sends_email: bool,
    email_rate_limit: dict[str, Any] | None = None,
    use_cached_counts: bool = False,
    user: User | None = None,
) -> AudienceSize:
    team = Team.objects.get(id=team_id)
    audience_limit = resolve_batch_audience_limit(team_id, sends_email=sends_email, email_rate_limit=email_rate_limit)
    # Preview matches the actual send: with dedup active, "affected" is the number of
    # sends (unique emails + email-less persons), not the number of matching persons.
    # The applied key is echoed back so the frontend labels the count from the response
    # instead of guessing whether the dedup actually ran.
    realtime_cohort = realtime_audience_cohort(team.project_id, filters) if group_type_index is None else None
    if realtime_cohort is not None:
        # The send reads the realtime pipeline's Postgres table, which this process can't query. The
        # cohort's count from its periodic calculation stands in as an estimate, and the send skips the
        # email dedupe.
        return AudienceSize(
            affected=realtime_cohort.count or 0,
            total=_realtime_audience_total(team),
            limit=audience_limit.limit,
            dedupe_key=None,
            realtime_cohort=realtime_cohort_status(realtime_cohort),
            rate_limited=audience_limit.rate_limited,
        )
    # A realtime cohort's count and send read no masked property, so only the ClickHouse count is checked.
    reject_audience_reading_restricted_properties(team, filters, user)
    # Before the cached count, so a count from before an edit can't approve an audience the send refuses.
    with unevaluable_filters_as_validation_errors():
        reject_uncalculated_cohorts(team.project_id, with_person_test_account_filters(team, filters))
    applied_dedupe_key = dedupe_key if group_type_index is None else None
    if applied_dedupe_key == EMAIL_DEDUPE_KEY and not (can_read_email(user, team.pk) and can_read_email(None, team.pk)):
        # The deduped count groups people by email, so it matches the send only when both this user and the
        # send, which runs without a user, can read email. The person count is never smaller than the deduped
        # count, so a launch that checks it against the audience limit stays safe.
        applied_dedupe_key = None
    blast_radius = _cached_count_audience(
        team, filters, group_type_index, applied_dedupe_key, user, reuse_cached=use_cached_counts
    )

    mixed_realtime_cohort = (
        find_realtime_behavioral_cohort(team.project_id, _top_level_cohort_ids(filters))
        if group_type_index is None
        else None
    )
    return AudienceSize(
        affected=blast_radius.affected,
        total=blast_radius.total,
        limit=audience_limit.limit,
        dedupe_key=applied_dedupe_key,
        rate_limited=audience_limit.rate_limited,
        skipped_test_account_filters=(
            skipped_test_account_filter_keys(team, filters) if group_type_index is None else []
        ),
        realtime_cohort_with_other_conditions=(
            RealtimeAudienceCohort(
                id=mixed_realtime_cohort.pk,
                name=str(mixed_realtime_cohort.name),
                ready=realtime_cohort_is_ready(mixed_realtime_cohort),
                can_finish=realtime_cohort_can_finish(mixed_realtime_cohort),
            )
            if mixed_realtime_cohort is not None
            else None
        ),
    )


def get_account_audience_size(
    *, team_id: int, filters: dict, sends_email: bool, email_rate_limit: dict[str, Any] | None = None
) -> AudienceSize:
    team = Team.objects.get(id=team_id)
    audience_limit = resolve_batch_audience_limit(team_id, sends_email=sends_email, email_rate_limit=email_rate_limit)
    return AudienceSize(
        affected=get_account_audience_count(team, filters),
        total=get_account_audience_count(team, {"audience_type": "accounts"}),
        limit=audience_limit.limit,
        dedupe_key=None,
        rate_limited=audience_limit.rate_limited,
    )


def get_account_audience_ids_page(*, team_id: int, filters: dict, cursor: str | None) -> AudiencePage:
    ids = get_account_audience_page(Team.objects.get(id=team_id), filters, cursor)
    return AudiencePage(ids=ids, has_more=len(ids) == ACCOUNT_BATCH_SIZE)


def get_account_group_type_name(team_id: int) -> str | None:
    return _get_account_group_type_name(Team.objects.get(id=team_id))
