from typing import Literal, get_args

from posthog.models.organization import ProductFeature

RetentionPeriod = Literal["30d", "90d", "6m", "1y", "5y"]

VALID_RETENTION_PERIODS: list[str] = list(get_args(RetentionPeriod))
RETENTION_PERIOD_DAYS: dict[str, int] = {"30d": 30, "90d": 90, "6m": 180, "1y": 365, "5y": 365 * 5}
RETENTION_PERIOD_BY_MONTHS: dict[int, str] = {1: "30d", 3: "90d", 6: "6m", 12: "1y", 60: "5y"}


def retention_period_in_days(retention_period: str | None) -> int:
    """How long this project keeps a recording, in days.

    An unset or unrecognized period reads as the shortest the product offers, so a caller sizing a
    scan by it reads too little rather than too much.
    """
    return RETENTION_PERIOD_DAYS.get(retention_period or "", RETENTION_PERIOD_DAYS["30d"])


def parse_feature_to_entitlement(retention_feature: ProductFeature | None) -> str | None:
    if retention_feature is None:
        return None

    retention_limit: int | None = retention_feature.get("limit")
    retention_unit: str | None = retention_feature.get("unit")

    if retention_limit is None or retention_unit is None:
        return None

    highest_retention_entitlement: str | None
    match retention_unit.lower():
        case "day" | "days":
            highest_retention_entitlement = f"{retention_limit}d"
        case "month" | "months":
            highest_retention_entitlement = RETENTION_PERIOD_BY_MONTHS.get(retention_limit)
        case "year" | "years":
            highest_retention_entitlement = f"{retention_limit}y"
        case _:
            return None

    if not validate_retention_period(highest_retention_entitlement):
        return None

    return highest_retention_entitlement


def validate_retention_period(retention_period: str | None) -> bool:
    return retention_period is not None and retention_period in VALID_RETENTION_PERIODS


def retention_violates_entitlement(current_retention: str, highest_retention_entitlement: str) -> bool:
    return VALID_RETENTION_PERIODS.index(current_retention) > VALID_RETENTION_PERIODS.index(
        highest_retention_entitlement
    )
