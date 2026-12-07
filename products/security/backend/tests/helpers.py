from collections.abc import Iterator
from contextlib import contextmanager
from itertools import count
from typing import Any

from unittest.mock import patch

from posthoganalytics.types import FeatureFlagResult

from posthog.redis import get_client

from products.security.backend.logic.snapshot import GENERATED_AT_KEY, reset_memo, write_snapshot

_ids = count(1)


def _rule(overrides: dict[str, Any], **defaults: Any) -> dict[str, Any]:
    return {"id": f"01920000-0000-7000-8000-{next(_ids):012d}", "expiresAt": None, **defaults, **overrides}


def block_rule(**overrides: Any) -> dict[str, Any]:
    return _rule(overrides, targetType="email", targetValue="blocked@example.com", effect="block", scope="all_access")


def exempt_rule(**overrides: Any) -> dict[str, Any]:
    return _rule(overrides, targetType="email", targetValue="exempt@example.com", effect="exempt", scope="email_code")


def seed_rules(*rules: dict[str, Any]) -> None:
    get_client().delete(GENERATED_AT_KEY)
    assert write_snapshot(f"test-{next(_ids)}", list(rules)).applied
    reset_memo()


@contextmanager
def enforcing(*surfaces: str) -> Iterator[None]:
    """Turns refusals on for these surfaces, as the enforcement flag's payload would."""
    payload = dict.fromkeys(surfaces, True)
    with (
        patch("products.security.backend.logic.enforcement._enforcement_payload", return_value=payload),
        patch(
            "products.security.backend.logic.enforcement.posthoganalytics.get_feature_flag_result",
            return_value=FeatureFlagResult.from_value_and_payload("security-access-enforcement", True, payload),
        ),
    ):
        yield
