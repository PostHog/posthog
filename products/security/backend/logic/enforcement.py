import json
from typing import Any

import structlog
import posthoganalytics

from ..facade.enums import Surface

logger = structlog.get_logger(__name__)

ENFORCEMENT_FLAG = "security-access-enforcement"


def _enforcement_payload() -> dict[str, Any]:
    payload = posthoganalytics.get_feature_flag_payload(
        ENFORCEMENT_FLAG,
        ENFORCEMENT_FLAG,
        only_evaluate_locally=True,
        send_feature_flag_events=False,
    )
    if isinstance(payload, str):
        payload = json.loads(payload)
    return payload if isinstance(payload, dict) else {}


def is_enforced(surface: Surface) -> bool:
    """Whether the enforcement flag turns refusals on for this surface.

    Reads the locally polled flag definitions, so it never waits on the network. Anything other
    than a literal true, including missing definitions or an error, leaves the surface logging only.
    """
    try:
        return _enforcement_payload().get("app" if surface == Surface.ACCOUNT else surface.value) is True
    except Exception:
        logger.warning("security_access_enforcement_flag_unreadable", exc_info=True)
        return False


def require_enforcement(surface: Surface) -> bool:
    result = posthoganalytics.get_feature_flag_result(
        ENFORCEMENT_FLAG,
        ENFORCEMENT_FLAG,
        only_evaluate_locally=True,
        send_feature_flag_events=False,
    )
    if result is None:
        raise ValueError("Access enforcement is unavailable")
    if result.get_value() is False:
        raise ValueError("Access enforcement confirmation is unavailable")
    if surface == Surface.ACCOUNT:
        surface = Surface.APP
    payload = result.payload
    if isinstance(payload, str):
        payload = json.loads(payload)
    value = payload.get(surface.value) if isinstance(payload, dict) else None
    if value is not True:
        raise ValueError("Access enforcement is unavailable")
    return True
