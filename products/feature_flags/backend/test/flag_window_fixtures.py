import dataclasses
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from posthog.test.base import BaseTest

from posthog.models.activity_logging.activity_log import ActivityLog

from products.feature_flags.backend.flag_windows.exposure import ExposureCounts
from products.feature_flags.backend.flag_windows.query import ConditionMatch, SplitCounts
from products.feature_flags.backend.models.feature_flag import FeatureFlag


def split(exposed: int, unexposed: int, errors: tuple[int, int] = (0, 0)) -> SplitCounts:
    return SplitCounts(
        with_flag=exposed + unexposed,
        exposed=exposed,
        unexposed=unexposed,
        exposed_with_errors=errors[0],
        unexposed_with_errors=errors[1],
        unexposed_one_in=1,
    )


def exposure_counts(
    counts: SplitCounts,
    by_variant: Mapping[str, int] | None = None,
    in_condition: Mapping[ConditionMatch, SplitCounts] | None = None,
) -> ExposureCounts:
    return ExposureCounts(**dataclasses.asdict(counts), by_variant=by_variant or {}, in_condition=in_condition or {})


def rollout_filters(rollout: int, payloads: dict[str, Any] | None = None) -> dict[str, Any]:
    filters: dict[str, Any] = {"groups": [{"properties": [], "rollout_percentage": rollout}]}
    if payloads is not None:
        filters["payloads"] = payloads
    return filters


class FlagEdits(BaseTest):
    def _flag(self, rollout: int, key: str = "new-checkout", **fields: Any) -> FeatureFlag:
        flag = FeatureFlag.objects.create(team=self.team, key=key, filters=rollout_filters(rollout), **fields)
        # Creating the row logs an entry of its own, now.
        ActivityLog.objects.filter(team_id=self.team.pk, item_id=str(flag.pk)).delete()
        return flag

    def _edit(
        self, flag: FeatureFlag, before: int, after: int, at: datetime, payloads: dict[str, Any] | None = None
    ) -> None:
        FeatureFlag.objects.filter(pk=flag.pk).update(filters=rollout_filters(after, payloads))
        entry = ActivityLog.objects.create(
            team_id=self.team.pk,
            scope="FeatureFlag",
            item_id=str(flag.pk),
            activity="updated",
            detail={
                "changes": [
                    {
                        "field": "filters",
                        "before": rollout_filters(before, payloads),
                        "after": rollout_filters(after, payloads),
                    }
                ]
            },
        )
        ActivityLog.objects.filter(pk=entry.pk).update(created_at=at)
