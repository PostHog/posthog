from posthog.models.organization import ProductFeature

from products.session_replay.backend.facade.contracts import VALID_RETENTION_PERIODS, RetentionPeriodCheck

RETENTION_PERIOD_DAYS = {"30d": 30, "90d": 90, "6m": 180, "1y": 365, "5y": 365 * 5}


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

    match retention_unit.lower():
        case "day" | "days":
            highest_retention_entitlement = f"{retention_limit}d"
        case "month" | "months":
            if retention_limit == 6:
                highest_retention_entitlement = "6m"
            elif retention_limit < 12:
                highest_retention_entitlement = f"{retention_limit * 30}d"
            else:
                highest_retention_entitlement = f"{retention_limit // 12}y"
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


def check_retention_period(
    retention_period: str | None, retention_feature: ProductFeature | None
) -> RetentionPeriodCheck:
    longest_allowed = parse_feature_to_entitlement(retention_feature)
    if longest_allowed is None:
        return RetentionPeriodCheck(verdict="no_entitlement", longest_allowed=None)
    if retention_period is None or not validate_retention_period(retention_period):
        return RetentionPeriodCheck(verdict="invalid_period", longest_allowed=longest_allowed)
    if retention_violates_entitlement(retention_period, longest_allowed):
        return RetentionPeriodCheck(verdict="exceeds_entitlement", longest_allowed=longest_allowed)
    return RetentionPeriodCheck(verdict="allowed", longest_allowed=longest_allowed)
