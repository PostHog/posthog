import structlog

from posthog.models.instance_setting import get_instance_setting
from posthog.ph_client import feature_enabled_or_false
from posthog.utils import get_instance_region

logger = structlog.get_logger(__name__)

RECALCULATION_ENABLED_SETTING = "EXPERIMENTS_RECALCULATION_ENABLED"

RECALCULATION_PAUSED_FEATURE_FLAG = "experiment-recalculation-paused"


def recalculation_enabled() -> bool:
    try:
        return bool(get_instance_setting(RECALCULATION_ENABLED_SETTING))
    except Exception:
        # Fail open: a read error means Postgres is failing, and then no run row can be written either.
        logger.warning("recalculation_enabled_read_failed", exc_info=True)
        return True


def team_recalculation_paused(team_id: int) -> bool:
    # US and EU evaluate the same flag definitions, and each region allocates its own team ids. A condition on
    # the project `id` must also filter on `region`, or it pauses the same-numbered team in the other region.
    region = get_instance_region() or "DEV"
    try:
        return feature_enabled_or_false(
            RECALCULATION_PAUSED_FEATURE_FLAG,
            str(team_id),
            groups={"project": f"{region}:{team_id}"},
            group_properties={"project": {"id": str(team_id), "region": region}},
            only_evaluate_locally=True,
            send_feature_flag_events=False,
        )
    except Exception:
        logger.warning("team_recalculation_paused_read_failed", team_id=team_id, exc_info=True)
        return False


def recalculation_enabled_for_team(team_id: int) -> bool:
    return recalculation_enabled() and not team_recalculation_paused(team_id)
